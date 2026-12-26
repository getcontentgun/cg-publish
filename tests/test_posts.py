import asyncio
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest

from app.posts import MAX_INSTAGRAM_CHARS, new_id
from tests.conftest import (
    INTERNAL_KEY,
    KEEP_KEY,
    NOW,
    bearer,
    connect,
    running,
    settled,
    stored,
    write_tenants_file,
)
from tests.fake_assets import FakeAssets
from tests.fake_graph import PAGE_TOKEN, TOKEN, failure

pytestmark = pytest.mark.usefixtures("no_delays")

ACME = bearer("acme-key")
HOUR = 3600
DAY = 24 * HOUR


def output(number, tenant="acme"):
    return f"https://files.example/o/{tenant}/{str(number) * 32}/demo-card_4x5_1a2b3c4d.png"


def film(number, tenant="acme"):
    return f"https://files.example/o/{tenant}/{str(number) * 32}/video_1a2b3c4d.mp4"


def at(seconds, hours=1):
    """A time after NOW, the way a client in another zone writes it."""
    return datetime.fromtimestamp(NOW + seconds, timezone(timedelta(hours=hours))).isoformat()


def utc(seconds):
    return datetime.fromtimestamp(NOW + seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


FIELDS = {
    "alt_texts": ["A red card", ""],
    "ai_generated": True,
    "collaborators": ["partner", "guest"],
    "place_id": "42",
    "first_comment": "Read more",
}


def draft(**changes):
    body = {"text": "Hello", "channels": ["instagram", "facebook"], "media": [output(1)]}
    return {name: value for name, value in (body | changes).items() if value is not ...}


@pytest.fixture
async def client(config, clock, fake, fake_assets):
    connect(config, "acme")
    connect(config, "studio")
    async with running(config, clock) as opened:
        yield opened


async def create(client, headers=ACME, **changes):
    response = await client.post("/v1/posts", json=draft(**changes), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["post"]


async def fetch(client, post_id):
    response = await client.get(f"/v1/posts/{post_id}", headers=ACME)
    assert response.status_code == 200, response.text
    return response.json()["post"]


def statuses(post):
    return {target["channel"]: target["status"] for target in post["targets"]}


async def test_a_planned_post_waits_and_its_media_are_kept(client, fake, fake_assets):
    post = await create(client, publish_at=at(HOUR), media=[output(1), output(2)], text=" Hi\n")
    waiting = {
        "status": "scheduled",
        "published_at": None,
        "published_id": None,
        "permalink": None,
        "error": None,
        "ai_label": None,
        "cover": None,
        "comment": None,
    }
    assert post == {
        "id": post["id"],
        "text": "Hi",
        "publish_at": utc(HOUR),
        "media": [FakeAssets.url_of("acme", output(number)) for number in (1, 2)],
        "cover": "",
        "alt_texts": ["", ""],
        "ai_generated": False,
        "collaborators": [],
        "place_id": "",
        "first_comment": "",
        "tiktok": None,
        "youtube": None,
        "targets": [{"channel": "instagram"} | waiting, {"channel": "facebook"} | waiting],
        "created_at": utc(0),
        "updated_at": utc(0),
    }
    kept = [(call.tenant, call.url, call.until) for call in fake_assets.calls]
    assert kept == [("acme", output(number), NOW + HOUR + 7 * DAY) for number in (1, 2)]
    assert fake_assets.requests[0].headers["authorization"] == f"Bearer {KEEP_KEY}"
    assert await fetch(client, post["id"]) == post
    await settled(client)
    assert fake.calls == []


async def test_without_a_time_a_post_goes_out_at_once(client, fake):
    post = await create(client)
    assert statuses(post) == {"instagram": "publishing", "facebook": "publishing"}
    await settled(client)
    done = await fetch(client, post["id"])
    assert statuses(done) == {"instagram": "published", "facebook": "published"}
    instagram, facebook = done["targets"]
    assert instagram["published_at"] == facebook["published_at"] == utc(0)
    address = f"https://www.instagram.com/p/{instagram['published_id']}/"
    assert instagram["permalink"] == address
    assert facebook["permalink"] == f"https://www.facebook.com/{facebook['published_id']}"
    kept = FakeAssets.url_of("acme", output(1))
    assert [body["image_url"] for body in fake.bodies("media")] == [kept]
    assert [body["url"] for body in fake.bodies("photos")] == [kept]


async def test_the_optional_fields_come_back_and_reach_meta(client, fake):
    written = {"collaborators": ["@partner", " guest"], "first_comment": " Read more\n"}
    post = await create(client, media=[output(1), output(2)], **(FIELDS | written))
    assert {name: post[name] for name in FIELDS} == FIELDS
    await settled(client)
    done = await fetch(client, post["id"])
    assert {name: done[name] for name in FIELDS} == FIELDS
    added = {"status": "published", "error": None}
    instagram, facebook = done["targets"]
    assert (instagram["ai_label"], instagram["comment"]) == (None, added)
    assert (facebook["ai_label"], facebook["comment"]) == (added, added)

    *slides, carousel = fake.bodies("media")
    assert [slide.get("alt_text") for slide in slides] == ["A red card", None]
    assert carousel["is_ai_generated"] is True
    assert (carousel["collaborators"], carousel["location_id"]) == (["partner", "guest"], "42")
    assert [photo.get("alt_text_custom") for photo in fake.bodies("photos")] == ["A red card", None]
    assert [body["place"] for body in fake.bodies("feed")] == ["42"]
    assert fake.bodies("edit") == [{"is_ai_generated": True}]
    assert fake.bodies("comments") == [{"message": "Read more"}] * 2


async def test_a_video_goes_out_as_a_reel_with_its_cover(client, fake, fake_assets):
    fields = {"ai_generated": True, "place_id": "42", "first_comment": "Read more"}
    post = await create(client, media=[film(1)], cover=output(2), **fields)
    video, cover = (FakeAssets.url_of("acme", url) for url in (film(1), output(2)))
    assert (post["media"], post["cover"], post["alt_texts"]) == ([video], cover, [""])
    kept = [(call.url, call.until) for call in fake_assets.calls]
    assert kept == [(film(1), NOW + 7 * DAY), (output(2), NOW + 7 * DAY)]
    timeouts = [request.extensions["timeout"]["read"] for request in fake_assets.requests]
    assert timeouts == [100, 20]
    assert statuses(post) == {"instagram": "publishing", "facebook": "publishing"}

    await settled(client)
    done = await fetch(client, post["id"])
    assert statuses(done) == {"instagram": "published", "facebook": "published"}
    instagram, facebook = done["targets"]
    added = {"status": "published", "error": None}
    parts = ("ai_label", "cover", "comment")
    assert [instagram[part] for part in parts] == [None, None, added]
    assert [facebook[part] for part in parts] == [None, added, added]
    assert facebook["permalink"] == f"https://www.facebook.com/{facebook['published_id']}"

    (reel,) = fake.bodies("media")
    assert (reel["video_url"], reel["cover_url"], reel["location_id"]) == (video, cover, "42")
    (upload,) = [call for call in fake.calls if call.kind == "upload"]
    assert upload.request.headers["file_url"] == video
    (finish,) = fake.bodies("finish")
    assert (finish["description"], finish["place"]) == ("Hello", "42")
    assert [str(call.request.url) for call in fake.calls if call.kind == "file"] == [cover]
    assert fake.bodies("edit") == []


@pytest.mark.parametrize(
    ("facts", "message"),
    [
        ({"seconds": 90, "width": 540, "height": 960}, None),
        ({"width": 960, "height": 540}, None),
        ({"width": 1366, "height": 768}, None),
        ({"width": 1080, "height": 1350}, None),
        (
            {"seconds": 90.5},
            "media: Facebook takes a video of at most 90 seconds, and this one has 90.5. It can go "
            "to another channel.",
        ),
        (
            {"width": 1080, "height": 2340},
            "media: Facebook takes a video from 9:16 to 16:9 only, and this one has 1080 x 2340 "
            "pixels. It can go to another channel.",
        ),
        (
            {"width": 1920, "height": 800},
            "media: Facebook takes a video from 9:16 to 16:9 only, and this one has 1920 x 800 ",
        ),
        (
            {"width": 360, "height": 640},
            "media: Facebook takes a video of at least 540 pixels on the shorter side, and this "
            "one has 360 x 640 pixels. It can go to another channel.",
        ),
        (
            {"width": 854, "height": 480},
            "media: Facebook takes a video of at least 540 pixels on the shorter side, and this "
            "one has 854 x 480 pixels.",
        ),
    ],
)
async def test_the_limits_of_facebook_hold_for_facebook_only(client, fake_assets, facts, message):
    fake_assets.video |= facts
    planned = {"media": [film(1)], "publish_at": at(HOUR)}
    response = await client.post("/v1/posts", json=draft(**planned), headers=ACME)
    if message is None:
        assert response.status_code == 201, response.text
        return
    assert response.status_code == 400
    assert response.json()["error"].startswith(message)
    post = await create(client, channels=["instagram"], **planned)
    # A change must not get around it.
    path = f"/v1/posts/{post['id']}"
    changed = await client.patch(path, json={"channels": ["facebook"]}, headers=ACME)
    assert (changed.status_code, changed.json()) == (400, response.json())
    assert await fetch(client, post["id"]) == post


@pytest.mark.parametrize(
    ("publish_at", "seconds"),
    [
        (at(HOUR), HOUR),
        (at(HOUR, hours=-5), HOUR),
        (utc(HOUR), HOUR),
        (at(-59), -59),
        (at(180 * DAY), 180 * DAY),
    ],
)
async def test_a_time_with_an_offset_is_taken(client, publish_at, seconds):
    assert (await create(client, publish_at=publish_at))["publish_at"] == utc(seconds)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"publish_at": "2027-01-10T18:00:00"}, "publish_at: needs the offset from UTC, as in"),
        ({"publish_at": "2027-01-10"}, "publish_at: needs the offset from UTC"),
        ({"publish_at": "tomorrow"}, "publish_at: must be an ISO 8601 time such as"),
        ({"publish_at": ""}, "publish_at: must be an ISO 8601 time"),
        ({"publish_at": None}, "publish_at: must be an ISO 8601 time"),
        ({"publish_at": NOW + HOUR}, "publish_at: must be an ISO 8601 time"),
        ({"publish_at": at(-61)}, "publish_at: The time has passed already."),
        ({"publish_at": at(180 * DAY + 1)}, "publish_at: The time may be at most 180 days ahead."),
        ({"publishAt": at(HOUR)}, "publishAt: Extra inputs are not permitted."),
        ({"text": ...}, "text: Field required."),
        ({"text": "  \n"}, "text: String should have at least 1 character."),
        ({"text": "x" * 2201}, "text: Instagram takes at most 2200 characters, and this text has"),
        ({"text": "x" * 20_001}, "text: String should have at most 20000 characters."),
        ({"channels": ...}, "channels: Field required."),
        ({"channels": []}, "channels: List should have at least 1 item"),
        (
            {"channels": ["threads"]},
            "channels.0: Input should be 'instagram', 'facebook', 'tiktok', 'youtube' or "
            "'linkedin'.",
        ),
        ({"media": []}, "media: List should have at least 1 item"),
        ({"media": [output(1)] * 21}, "media: List should have at most 20 items"),
        ({"media": [output(1), output(2, "studio")]}, "media: Every entry must be the URL of a"),
        ({"media": ["https://files.example/o/acme/x/card.gif"]}, "media: Every entry must be"),
        ({"media": ["https://files.example/o/acme/../studio/x/a.png"]}, "media: Every entry must"),
        ({"media": ["https://files.example/o/acme/x/card.png?a=b"]}, "media: Every entry must be"),
        ({"media": ["https://elsewhere.example/o/acme/x/card.png"]}, "media: Every entry must be"),
        ({"media": [film(1, "studio")]}, "media: Every entry must be the URL of a PNG or a PDF"),
        ({"media": [film(1).replace(".mp4", ".mov")]}, "media: Every entry must be the URL of a"),
        ({"media": [film(1), output(2)]}, "media: A post with a video shows nothing else."),
        ({"media": [film(1), film(1)]}, "media: A post with a video shows nothing else."),
        ({"media": [film(1)], "alt_texts": ["A film"]}, "alt_texts: Only images have them, and "),
        ({"media": [film(1)], "alt_texts": ["", ""]}, "alt_texts: Give one per image, so 1 in "),
        ({"cover": output(2)}, "cover: Only a video has one, and this post shows images."),
        ({"media": [film(1)], "cover": film(2)}, "cover: It must be the URL of a PNG that this "),
        ({"media": [film(1)], "cover": output(2, "studio")}, "cover: It must be the URL of a PNG"),
        ({"media": [film(1)], "cover": None}, "cover: Input should be a valid string."),
        ({"alt_texts": ["One", "Two"]}, "alt_texts: Give one per image, so 1 in this post, and an"),
        ({"alt_texts": ["x" * 1001]}, "alt_texts.0: String should have at most 1000 characters."),
        ({"alt_texts": None}, "alt_texts: Input should be a valid list."),
        ({"ai_generated": None}, "ai_generated: Input should be a valid boolean."),
        ({"collaborators": ["a", "b", "c", "d"]}, "collaborators: List should have at most 3 item"),
        ({"collaborators": ["Acme GmbH"]}, "collaborators.0: must be the user name of an Instagra"),
        (
            {"collaborators": ["partner"], "channels": ["facebook"]},
            "collaborators: Only Instagram takes this, and the post does not go there.",
        ),
        ({"place_id": "Berlin"}, "place_id: must be the number of a Facebook page with an address"),
        ({"place_id": 42}, "place_id: Input should be a valid string."),
        ({"first_comment": None}, "first_comment: Input should be a valid string."),
        ({"first_comment": "x" * 2201}, "first_comment: Instagram takes at most 2200 characters, "),
        ({"first_comment": "x" * 8001}, "first_comment: String should have at most 8000 character"),
    ],
)
async def test_what_cannot_be_published_is_refused_with_a_sentence(
    client, fake_assets, changes, message
):
    response = await client.post("/v1/posts", json=draft(**changes), headers=ACME)
    assert response.status_code == 400
    assert response.json()["ok"] is False
    assert response.json()["error"].startswith(message)
    assert response.json()["error"].endswith(".")
    assert fake_assets.calls == []
    listed = await client.get("/v1/posts", headers=ACME)
    assert listed.json() == {"ok": True, "posts": []}


async def test_twenty_media_and_a_long_text_for_facebook_are_fine(client):
    media = [output(number % 9) for number in range(20)]
    text = "x" * (MAX_INSTAGRAM_CHARS + 1)
    post = await create(
        client, media=media, text=text, channels=["facebook", "facebook"], publish_at=at(HOUR)
    )
    assert post["media"] == [FakeAssets.url_of("acme", url) for url in media]
    assert statuses(post) == {"facebook": "scheduled"}


async def test_a_channel_must_be_connected(config, clock, fake, fake_assets):
    async with running(config, clock) as client:
        response = await client.post("/v1/posts", json=draft(), headers=ACME)
        assert response.status_code == 400
        expected = "channels: Instagram is not connected for this tenant."
        assert response.json()["error"] == expected
        connect(config, "acme", instagram_id=None)
        response = await client.post("/v1/posts", json=draft(), headers=ACME)
        assert response.json()["error"] == expected
        await create(client, channels=["facebook"])
    assert len(fake_assets.calls) == 1


@pytest.mark.parametrize(
    ("answer", "status", "message"),
    [
        (
            httpx.Response(404, json={"ok": False, "error": "The output has expired."}),
            400,
            "media: Image 2 cannot be used. The output has expired.",
        ),
        (httpx.Response(401, json={"ok": False, "error": "Unauthorized."}), 503, "The storage of"),
        (httpx.Response(503, text="<html>"), 503, "The storage of the media is not available"),
        (httpx.Response(200, json={"ok": True}), 503, "The storage of the media is not available"),
        (httpx.ConnectError("no route"), 503, "The storage of the media is not available"),
    ],
)
async def test_without_kept_media_there_is_no_post(client, fake_assets, answer, status, message):
    kept = httpx.Response(200, json={"url": "https://files.example/p/1.png", "expires_at": 1})
    fake_assets.answer(kept, answer)
    response = await client.post(
        "/v1/posts", json=draft(media=[output(1), output(2)]), headers=ACME
    )
    assert response.status_code == status
    assert response.json()["error"].startswith(message)
    assert (await client.get("/v1/posts", headers=ACME)).json()["posts"] == []


EXPIRED = httpx.Response(404, json={"ok": False, "error": "The file has expired."})
VIDEO_KEPT = {"url": "https://files.example/p/1.mp4", "expires_at": 1}
FACTS = {"seconds": 12.5, "width": 1080, "height": 1920}


@pytest.mark.parametrize(
    ("answers", "status", "message"),
    [
        ([EXPIRED], 400, "media: The video cannot be used. The file has expired."),
        (
            [httpx.Response(200, json=VIDEO_KEPT | {"video": FACTS}), EXPIRED],
            400,
            "cover: The image cannot be used. The file has expired.",
        ),
        ([httpx.Response(200, json=VIDEO_KEPT)], 503, "The storage of the media is not available"),
        (
            [httpx.Response(200, json=VIDEO_KEPT | {"video": FACTS | {"width": 0}})],
            503,
            "The storage of the media is not available",
        ),
        (
            [httpx.Response(200, json=VIDEO_KEPT | {"video": FACTS | {"seconds": None}})],
            503,
            "The storage of the media is not available",
        ),
    ],
)
async def test_without_a_kept_video_there_is_no_post(client, fake_assets, answers, status, message):
    fake_assets.answer(*answers)
    body = draft(media=[film(1)], cover=output(2))
    response = await client.post("/v1/posts", json=body, headers=ACME)
    assert response.status_code == status
    assert response.json()["error"].startswith(message)
    assert (await client.get("/v1/posts", headers=ACME)).json()["posts"] == []


async def test_the_same_post_twice_is_refused_for_ten_minutes(client, clock):
    first = await create(client)
    await settled(client)
    clock.now += 10 * 60 - 1
    response = await client.post("/v1/posts", json=draft(), headers=ACME)
    assert response.status_code == 409
    expected = f"This post exists already as {first['id']}, created less than 10 minutes ago."
    assert response.json()["error"] == expected
    clock.now += 1
    assert (await create(client))["id"] != first["id"]


async def test_two_equal_requests_at_the_same_time_make_one_post(client, fake, fake_assets):
    fake_assets.gate = asyncio.Event()
    requests = [
        asyncio.create_task(client.post("/v1/posts", json=draft(), headers=ACME)) for _ in range(2)
    ]
    while len(fake_assets.calls) < 2:
        await asyncio.sleep(0)
    fake_assets.gate.set()
    responses = await asyncio.gather(*requests)
    assert sorted(response.status_code for response in responses) == [201, 409]
    await settled(client)
    assert (fake.kinds.count("media_publish"), fake.kinds.count("photos")) == (1, 1)


async def test_what_differs_or_shows_nothing_is_no_double(client, fake):
    fake.answer("media_publish", failure(400, 9007, "Not ready"))
    await create(client)
    await settled(client)
    # Instagram refused it, Facebook has it.
    assert (await client.post("/v1/posts", json=draft(), headers=ACME)).status_code == 409
    again = await create(client, channels=["instagram"])
    assert again["targets"][0]["status"] == "publishing"
    await create(client, text="Another text")
    await create(client, media=[output(1), output(2)])
    await create(client, headers=bearer("studio-key"), media=[output(1, "studio")])

    planned = await create(client, text="Planned", publish_at=at(HOUR))
    await client.delete(f"/v1/posts/{planned['id']}", headers=ACME)
    await create(client, text="Planned", publish_at=at(HOUR))


async def test_the_list_is_filtered_by_time_and_status(client, clock):
    late = await create(client, text="late", publish_at=at(3 * HOUR))
    soon = await create(client, text="soon", publish_at=at(HOUR))
    now = await create(client, text="now")
    cancelled = await create(client, text="cancelled", publish_at=at(2 * HOUR))
    await client.delete(f"/v1/posts/{cancelled['id']}", headers=ACME)
    await settled(client)

    async def listed(**params):
        response = await client.get("/v1/posts", params=params, headers=ACME)
        assert response.status_code == 200, response.text
        return [post["text"] for post in response.json()["posts"]]

    assert await listed() == ["now", "soon", "cancelled", "late"]
    assert await listed(status="scheduled") == ["soon", "late"]
    assert await listed(status="published") == ["now"]
    assert await listed(**{"from": at(HOUR), "to": at(3 * HOUR)}) == ["soon", "cancelled"]
    assert await listed(**{"from": at(1), "status": "cancelled"}) == ["cancelled"]
    assert {late["id"], soon["id"], now["id"]} == {
        post["id"]
        for post in (await client.get("/v1/posts", headers=ACME)).json()["posts"]
        if post["text"] != "cancelled"
    }


async def test_a_plus_that_was_not_encoded_still_counts(client):
    await create(client, publish_at=at(HOUR))
    response = await client.get(f"/v1/posts?from={at(HOUR)}&to={at(2 * HOUR)}", headers=ACME)
    assert len(response.json()["posts"]) == 1


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("from=2027-01-10T18:00:00", "from: needs the offset from UTC"),
        ("to=soon", "to: must be an ISO 8601 time"),
        ("status=done", "status: Input should be 'scheduled', 'publishing'"),
    ],
)
async def test_a_wrong_filter_is_refused(client, query, message):
    response = await client.get(f"/v1/posts?{query}", headers=ACME)
    assert response.status_code == 400
    assert response.json()["error"].startswith(message)


async def test_a_post_of_another_tenant_does_not_exist(client):
    post = await create(client, publish_at=at(HOUR))
    path = f"/v1/posts/{post['id']}"
    for headers in (bearer("studio-key"), bearer(INTERNAL_KEY, "studio")):
        for response in (
            await client.get(path, headers=headers),
            await client.get(f"{path}/insights", headers=headers),
            await client.patch(path, json={"text": "Mine"}, headers=headers),
            await client.delete(path, headers=headers),
        ):
            assert response.status_code == 404
            assert response.json() == {"ok": False, "error": "Unknown post."}
        assert (await client.get("/v1/posts", headers=headers)).json()["posts"] == []
    assert await fetch(client, post["id"]) == post
    internal = await client.get(path, headers=bearer(INTERNAL_KEY, "acme"))
    assert internal.json()["post"] == post


@pytest.mark.parametrize("key", [None, "wrong-key", "quiet-key"])
async def test_every_route_needs_a_key_of_a_tenant_that_may_publish(client, key):
    headers = {} if key is None else bearer(key)
    path = f"/v1/posts/{new_id()}"
    for response in (
        await client.post("/v1/posts", json=draft(), headers=headers),
        await client.get("/v1/posts", headers=headers),
        await client.get(path, headers=headers),
        await client.get(f"{path}/insights", headers=headers),
        await client.patch(path, json={"text": "Hi"}, headers=headers),
        await client.delete(path, headers=headers),
    ):
        assert response.status_code == (403 if key == "quiet-key" else 401)
        assert response.json()["ok"] is False


async def test_a_change_leaves_the_rest_as_it_is(client, fake_assets, clock):
    before = await create(client, publish_at=at(HOUR))
    fake_assets.calls.clear()
    clock.now += 5
    response = await client.patch(
        f"/v1/posts/{before['id']}", json={"text": "Better"}, headers=ACME
    )
    assert response.status_code == 200
    assert response.json()["post"] == before | {"text": "Better", "updated_at": utc(5)}
    # The text alone needs no other media.
    assert fake_assets.calls == []


async def test_a_later_time_keeps_the_media_longer(client, fake_assets):
    post = await create(client, publish_at=at(HOUR), media=[output(1), output(2)])
    fake_assets.calls.clear()
    path = f"/v1/posts/{post['id']}"
    changed = await client.patch(path, json={"publish_at": at(5 * DAY)}, headers=ACME)
    assert changed.json()["post"]["publish_at"] == utc(5 * DAY)
    kept = [(call.url, call.until) for call in fake_assets.calls]
    assert kept == [(output(number), NOW + 12 * DAY) for number in (1, 2)]
    # Earlier than that they last long enough.
    fake_assets.calls.clear()
    changed = await client.patch(path, json={"publish_at": at(2 * DAY)}, headers=ACME)
    assert changed.json()["post"]["publish_at"] == utc(2 * DAY)
    assert fake_assets.calls == []


async def test_media_can_be_swapped_with_the_urls_of_the_answer(client, fake_assets):
    post = await create(client, publish_at=at(HOUR), media=[output(1), output(2)])
    fake_assets.calls.clear()
    media = [post["media"][1], output(3), post["media"][0]]
    response = await client.patch(f"/v1/posts/{post['id']}", json={"media": media}, headers=ACME)
    order = [output(2), output(3), output(1)]
    assert [call.url for call in fake_assets.calls] == order
    assert response.json()["post"]["media"] == [FakeAssets.url_of("acme", url) for url in order]


async def test_the_optional_fields_can_be_given_later_and_taken_away(client, fake_assets):
    post = await create(client, publish_at=at(HOUR), media=[output(1), output(2)])
    fake_assets.calls.clear()
    path = f"/v1/posts/{post['id']}"
    changed = await client.patch(path, json=FIELDS, headers=ACME)
    assert changed.json()["post"] == post | FIELDS
    # An answer can be sent back as it is.
    before = {name: post[name] for name in FIELDS}
    assert (await client.patch(path, json=before, headers=ACME)).json()["post"] == post
    await client.patch(path, json=FIELDS, headers=ACME)
    nothing = before | {"alt_texts": []}
    assert (await client.patch(path, json=nothing, headers=ACME)).json()["post"] == post
    assert fake_assets.calls == []


async def test_an_alt_text_stays_with_its_image(client):
    post = await create(
        client, publish_at=at(HOUR), media=[output(1), output(2)], alt_texts=["One", "Two"]
    )
    path = f"/v1/posts/{post['id']}"
    media = [post["media"][1], output(3), post["media"][0]]
    changed = await client.patch(path, json={"media": media}, headers=ACME)
    assert changed.json()["post"]["alt_texts"] == ["Two", "", "One"]
    changed = await client.patch(path, json={"publish_at": at(5 * DAY)}, headers=ACME)
    assert changed.json()["post"]["alt_texts"] == ["Two", "", "One"]
    changed = await client.patch(
        path, json={"media": [output(1)], "alt_texts": ["Only"]}, headers=ACME
    )
    assert changed.json()["post"]["alt_texts"] == ["Only"]


async def test_a_cover_can_be_given_swapped_and_taken_away(client, fake_assets):
    post = await create(client, publish_at=at(HOUR), media=[film(1)])
    path = f"/v1/posts/{post['id']}"

    async def change(**changes):
        fake_assets.calls.clear()
        response = await client.patch(path, json=changes, headers=ACME)
        assert response.status_code == 200, response.text
        return response.json()["post"], [call.url for call in fake_assets.calls]

    covered, asked = await change(cover=output(2))
    assert covered == post | {"cover": FakeAssets.url_of("acme", output(2))}
    assert asked == [film(1), output(2)]
    # An answer can be sent back as it is.
    same = {name: covered[name] for name in ("media", "cover", "alt_texts")}
    assert (await change(**same))[0] == covered
    later, asked = await change(publish_at=at(5 * DAY))
    assert (later["cover"], asked) == (covered["cover"], [film(1), output(2)])
    swapped, _ = await change(cover=output(3))
    assert swapped["cover"] == FakeAssets.url_of("acme", output(3))
    bare, asked = await change(cover="")
    assert (bare["cover"], bare["media"], asked) == ("", post["media"], [film(1)])


async def test_images_and_a_video_can_take_the_place_of_each_other(client):
    post = await create(client, publish_at=at(HOUR), media=[output(1)], alt_texts=["A red card"])
    path = f"/v1/posts/{post['id']}"
    film_with_cover = {"media": [film(1)], "cover": output(2)}
    changed = await client.patch(path, json=film_with_cover, headers=ACME)
    assert changed.json()["post"]["media"] == [FakeAssets.url_of("acme", film(1))]
    assert changed.json()["post"]["alt_texts"] == [""]

    refused = await client.patch(path, json={"media": [output(1)]}, headers=ACME)
    assert refused.status_code == 400
    assert refused.json()["error"] == (
        "cover: Only a video has one, and this post shows images. An empty text removes it."
    )
    # The kept copy of the video is no cover.
    kept = changed.json()["post"]["media"][0]
    refused = await client.patch(path, json={"cover": kept}, headers=ACME)
    assert refused.json()["error"].startswith("cover: It must be the URL of a PNG")
    changed = await client.patch(path, json={"media": [output(1)], "cover": ""}, headers=ACME)
    assert (changed.json()["post"]["media"], changed.json()["post"]["cover"]) == (post["media"], "")


async def test_channels_can_be_changed(client):
    post = await create(client, publish_at=at(HOUR), channels=["facebook"])
    path = f"/v1/posts/{post['id']}"
    changed = await client.patch(path, json={"channels": ["instagram"]}, headers=ACME)
    assert statuses(changed.json()["post"]) == {"instagram": "scheduled"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {},
            "Give at least one of text, channels, media, cover, alt_texts, ai_generated, "
            "collaborators, place_id, first_comment, tiktok, youtube, publish_at.",
        ),
        ({"text": ""}, "text: String should have at least 1 character."),
        ({"text": None}, "text: Input should be a valid string."),
        ({"publish_at": None}, "publish_at: must be an ISO 8601 time"),
        ({"publish_at": at(-HOUR)}, "publish_at: The time has passed already."),
        ({"media": [output(1, "studio")]}, "media: Every entry must be the URL"),
        ({"id": "po_1"}, "id: Extra inputs are not permitted."),
        ({"channels": ["instagram"]}, "text: Instagram takes at most 2200 characters"),
        ({"alt_texts": ["One", "Two"]}, "alt_texts: Give one per image, so 1 in this post"),
        ({"collaborators": ["partner"]}, "collaborators: Only Instagram takes this"),
        ({"first_comment": None}, "first_comment: Input should be a valid string."),
    ],
)
async def test_a_change_is_checked_like_a_new_post(client, change, message):
    post = await create(client, publish_at=at(HOUR), channels=["facebook"], text="x" * 2201)
    response = await client.patch(f"/v1/posts/{post['id']}", json=change, headers=ACME)
    assert response.status_code == 400
    assert response.json()["error"].startswith(message)
    assert await fetch(client, post["id"]) == post


async def test_a_change_to_now_publishes_at_once(client):
    post = await create(client, publish_at=at(HOUR))
    response = await client.patch(
        f"/v1/posts/{post['id']}", json={"publish_at": at(0)}, headers=ACME
    )
    assert statuses(response.json()["post"]) == {
        "instagram": "publishing",
        "facebook": "publishing",
    }
    await settled(client)
    done = await fetch(client, post["id"])
    assert statuses(done) == {"instagram": "published", "facebook": "published"}


async def test_in_the_last_minute_a_post_can_be_cancelled_but_not_changed(client, clock, fake):
    post = await create(client, publish_at=at(HOUR))
    path = f"/v1/posts/{post['id']}"
    clock.now += HOUR - 60
    response = await client.patch(path, json={"text": "Too late"}, headers=ACME)
    assert response.status_code == 409
    expected = "The post is due within a minute and can no longer be changed."
    assert response.json()["error"] == expected

    response = await client.delete(path, headers=ACME)
    assert response.status_code == 200
    assert statuses(response.json()["post"]) == {"instagram": "cancelled", "facebook": "cancelled"}
    clock.now += HOUR
    client.app.state.scheduler.tick()
    await settled(client)
    assert fake.calls == []


async def test_only_a_scheduled_post_can_be_changed_or_cancelled(client, fake):
    fake.answer("photos", failure(400, 100, "No"))
    post = await create(client)
    await settled(client)
    done = await fetch(client, post["id"])
    path = f"/v1/posts/{post['id']}"
    expected = (
        "Only a scheduled post can be changed or cancelled: instagram is published, "
        "facebook is failed."
    )
    for response in (
        await client.patch(path, json={"text": "Better"}, headers=ACME),
        await client.delete(path, headers=ACME),
    ):
        assert (response.status_code, response.json()["error"]) == (409, expected)
    assert await fetch(client, post["id"]) == done

    planned = await create(client, text="Planned", publish_at=at(HOUR))
    path = f"/v1/posts/{planned['id']}"
    assert (await client.delete(path, headers=ACME)).status_code == 200
    assert (await client.delete(path, headers=ACME)).status_code == 409
    assert (await client.patch(path, json={"text": "Back"}, headers=ACME)).status_code == 409


@pytest.mark.parametrize("rival", ["scheduler", "cancel", "change"])
async def test_a_change_that_was_overtaken_changes_nothing(client, clock, fake, fake_assets, rival):
    post = await create(client, publish_at=at(HOUR))
    path = f"/v1/posts/{post['id']}"
    fake_assets.calls.clear()
    fake_assets.gate = asyncio.Event()
    change = asyncio.create_task(
        client.patch(path, json={"text": "Slow", "media": [output(2)]}, headers=ACME)
    )
    while not fake_assets.calls:
        await asyncio.sleep(0)
    if rival == "scheduler":
        clock.now += HOUR
        client.app.state.scheduler.tick()
    elif rival == "cancel":
        await client.delete(path, headers=ACME)
    else:
        await client.patch(path, json={"text": "Quick"}, headers=ACME)
    fake_assets.gate.set()
    response = await change
    assert response.status_code == 409
    expected = "The post has changed in the meantime. Read it again."
    assert response.json()["error"] == expected
    await settled(client)
    now = await fetch(client, post["id"])
    assert now["text"] == ("Quick" if rival == "change" else "Hello")
    assert now["media"] == post["media"]


async def test_no_answer_holds_a_token(client, config, fake):
    said = f"Malformed access token {PAGE_TOKEN}"
    fake.answer("photos", failure(400, 190, said))
    post = await create(client)
    await settled(client)
    answers = [
        await client.get("/v1/channels", headers=ACME),
        await client.get("/v1/posts", headers=ACME),
        await client.get(f"/v1/posts/{post['id']}", headers=ACME),
    ]
    error = answers[-1].json()["post"]["targets"][1]["error"]
    assert "Malformed access token [redacted]" in error
    for answer in answers:
        assert not any(secret in answer.text for secret in (TOKEN, PAGE_TOKEN, KEEP_KEY))


async def test_a_tenant_that_is_switched_off_keeps_its_posts_but_cannot_reach_them(client, config):
    post = await create(client, publish_at=at(HOUR))
    write_tenants_file(config.tenants_file, {"acme": {"api_keys": [], "publish": False}})
    response = await client.get("/v1/posts", headers=bearer(INTERNAL_KEY, "acme"))
    assert response.status_code == 403
    with stored(config) as store:
        assert store.post("acme", post["id"]) is not None

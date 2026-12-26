import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import channel, tiktok
from app.channel import Content, Image, NotAgreed, Numbers, SignIn, TikTokOptions, Tokens, Video
from app.scheduler import MAYBE_OUT
from app.tiktok import TikTokError
from tests.conftest import (
    COVER,
    DAY,
    KEPT,
    NOW,
    VIDEO,
    Medium,
    agree,
    bearer,
    post_of,
    running,
    settled,
    store_post,
    stored,
)
from tests.fake_tiktok import OPEN_ID, POST_ID, refusal

TOKEN = "act.token-of-the-test-suite"
REDIRECT = "https://api.example/connect/tiktok/"
FILM = Video("https://files.example/p/acme/1/video.mp4", "https://files.example/p/acme/2/a.png", 42)
PICTURES = tuple(
    Image(f"https://files.example/p/{number}.png", "", f"https://files.example/p/{number}.jpg")
    for number in (1, 2)
)
ADDRESS = f"https://www.tiktok.com/@acme/video/{POST_ID}"
LOST = httpx.ReadTimeout("no answer")
UNREACHED = httpx.ConnectError("no route")


@pytest.fixture
def fake(platforms):
    return platforms.tiktok


@pytest.fixture
async def app(fake):
    async with channel.new_client() as client:
        yield tiktok.App(
            client,
            client_id="the-id",
            secret="the-secret",
            redirect_url=REDIRECT,
            clock=lambda: NOW,
            sleep=fake.sleep,
        )


@pytest.fixture
def account(app):
    return app.account(OPEN_ID, TOKEN)


def content_of(video=FILM, images=(), text="A film", ai_generated=False, **options):
    return Content(text, images, video, ai_generated=ai_generated, tiktok=TikTokOptions(**options))


def test_the_owner_agrees_to_all_that_the_service_needs(app):
    address = urlsplit(app.consent_url("the-state"))
    assert f"{address.scheme}://{address.netloc}{address.path}" == tiktok.CONSENT_URL
    assert parse_qs(address.query) == {
        "client_key": ["the-id"],
        "scope": ["user.info.basic,user.info.username,video.publish,video.list"],
        "response_type": ["code"],
        "redirect_uri": [REDIRECT],
        "state": ["the-state"],
        "disable_auto_auth": ["1"],
    }


async def test_a_code_is_worth_the_account_and_its_tokens(app, fake):
    tokens = Tokens("act.1", NOW + DAY, "rft.1", NOW + 365 * DAY)
    assert await app.sign_in("the-code") == SignIn(OPEN_ID, "acme", tokens)
    assert fake.bodies("token") == [
        {
            "client_id": "the-id",
            "client_secret": "the-secret",
            "grant_type": "authorization_code",
            "auth_code": "the-code",
            "redirect_uri": REDIRECT,
        }
    ]
    assert fake.calls[-1].request.headers["access-token"] == "act.1"
    assert fake.calls[-1].body["business_id"] == OPEN_ID


async def test_a_consent_that_lacks_a_permission_is_told(app, fake):
    fake.scope = "user.info.basic,user.info.username,video.list"
    with pytest.raises(NotAgreed, match="The consent lacks video.publish."):
        await app.sign_in("the-code")


async def test_new_tokens_take_the_place_of_the_old_ones(app, fake):
    fake.answer("refresh", LOST, refusal(50000))
    before = Tokens("act.0", NOW, "rft.0", NOW + DAY)
    assert await app.renew(before) == Tokens("act.1", NOW + DAY, "rft.1", NOW + 365 * DAY)
    asked = {(body["grant_type"], body["refresh_token"]) for body in fake.bodies("refresh")}
    assert (asked, fake.kinds.count("refresh")) == ({("refresh_token", "rft.0")}, 3)
    await app.revoke(before)
    assert fake.bodies("revoke")[0]["access_token"] == "act.0"


@pytest.mark.parametrize(
    ("answer", "message", "temporary", "unclear"),
    [
        (
            refusal(40002, "Invalid caption"),
            "TikTok rejected the request (code 40002): Invalid caption.",
            False,
            False,
        ),
        (
            refusal(40105, "Access token is incorrect or has been revoked"),
            "TikTok rejected the request (code 40105): The consent is no longer valid. Connect the "
            "account again.",
            False,
            False,
        ),
        (
            refusal(40118),
            "TikTok rejected the request (code 40118): TikTok has not approved ContentGun's app "
            "for this yet.",
            False,
            False,
        ),
        (
            refusal(40100, "Too many requests"),
            "TikTok rejected the request (code 40100): Too many requests.",
            True,
            False,
        ),
        (refusal(50000, ""), "TikTok failed (code 50000).", True, True),
        (httpx.Response(502, text="<html>"), "TikTok failed (HTTP 502).", True, True),
        (httpx.Response(200, text="<html>"), "TikTok failed (HTTP 200).", True, True),
        (httpx.Response(429, text=""), "TikTok rejected the request (HTTP 429).", True, False),
        (LOST, "TikTok did not answer in time.", True, True),
        (UNREACHED, "TikTok could not be reached.", True, False),
        (
            refusal(40002, f"Token {TOKEN} cannot fetch {FILM.url}"),
            "TikTok rejected the request (code 40002): Token [redacted] cannot fetch [redacted].",
            False,
            False,
        ),
    ],
)
async def test_a_failure_is_told_in_a_sentence(account, fake, answer, message, temporary, unclear):
    fake.answer("settings", answer)
    with pytest.raises(TikTokError) as failure:
        await account.limits()
    error = failure.value
    assert (error.message, error.temporary, error.unclear) == (message, temporary, unclear)


async def test_a_video_goes_out_with_one_request(account, fake):
    prepared = await account.prepare(content_of(ai_generated=True, own_brand=True, stitch=False))
    assert fake.kinds == ["settings"]
    assert (prepared.settles_later, prepared.container_id) == (True, None)
    assert await account.publish(prepared) == "v_pub_url~v2.1"
    assert fake.calls[-1].path == "business/video/publish/"
    assert fake.calls[-1].request.headers["access-token"] == TOKEN
    assert fake.calls[-1].body == {
        "business_id": OPEN_ID,
        "video_url": FILM.url,
        "custom_thumbnail_url": FILM.cover_url,
        "post_info": {
            "caption": "A film",
            "is_brand_organic": True,
            "is_branded_content": False,
            "is_ai_generated": True,
            "disable_comment": False,
            "disable_duet": False,
            "disable_stitch": True,
        },
    }


async def test_a_second_of_the_video_takes_the_place_of_the_cover(account):
    body = (await account.prepare(content_of(cover_at=1.5))).body
    assert body["post_info"]["thumbnail_offset"] == 1500
    assert "custom_thumbnail_url" not in body
    bare = (await account.prepare(content_of(Video(FILM.url, seconds=42)))).body
    assert "custom_thumbnail_url" not in bare and "thumbnail_offset" not in bare["post_info"]


async def test_images_go_out_as_jpeg_and_with_their_privacy(account, fake):
    prepared = await account.prepare(content_of(None, PICTURES, privacy="friends", comments=False))
    await account.publish(prepared)
    assert fake.calls[-1].path == "business/photo/publish/"
    assert fake.calls[-1].body == {
        "business_id": OPEN_ID,
        "photo_images": [image.jpeg_url for image in PICTURES],
        "post_info": {
            "caption": "A film",
            "is_brand_organic": False,
            "is_branded_content": False,
            "privacy_level": "MUTUAL_FOLLOW_FRIENDS",
            "disable_comment": True,
        },
    }


async def test_what_the_account_does_not_allow_is_off(account, fake):
    fake.settings |= {"comment_disabled": True, "duet_disabled": True, "stitch_disabled": True}
    about = (await account.prepare(content_of())).body["post_info"]
    assert about["disable_comment"] and about["disable_duet"] and about["disable_stitch"]


async def test_a_post_that_the_account_may_not_publish_is_refused_before_it_is_sent(account, fake):
    fake.settings["privacy_level_options"] = ["FOLLOWER_OF_CREATOR", "SELF_ONLY"]
    expected = 'cannot publish with the privacy "public". TikTok offers followers, private.'
    with pytest.raises(TikTokError, match=expected):
        await account.prepare(content_of(None, PICTURES))
    fake.settings["max_video_post_duration_sec"] = 41
    with pytest.raises(TikTokError, match="at most 41 seconds, and this one has 42."):
        await account.prepare(content_of())
    assert set(fake.kinds) == {"settings"}


@pytest.mark.parametrize("answer", [LOST, refusal(50002), httpx.Response(200, json={"code": 0})])
async def test_without_an_id_nobody_knows_whether_the_post_is_out(account, fake, answer):
    prepared = await account.prepare(content_of())
    fake.answer("video", answer)
    with pytest.raises(TikTokError) as failure:
        await account.publish(prepared)
    assert failure.value.unclear is True
    assert fake.kinds.count("video") == 1


async def test_a_post_is_asked_for_until_it_is_out(account, fake):
    fake.answer("status", LOST)
    assert await account.outcome("v_pub_url~v2.1") == POST_ID
    assert fake.bodies("status") == [{"business_id": OPEN_ID, "publish_id": "v_pub_url~v2.1"}] * 3
    assert fake.slept == [0.0, 5.0, 10.0]


@pytest.mark.parametrize(
    ("state", "message"),
    [
        (
            "FAILED frame_rate_check_failed",
            "TikTok could not publish the post (frame_rate_check_failed): TikTok takes a video "
            "with 23 to 60 frames per second.",
        ),
        (
            "FAILED something_new",
            "TikTok could not publish the post (something_new).",
        ),
        ("FAILED", "TikTok could not publish the post (no reason given)."),
    ],
)
async def test_the_reason_for_a_failed_post_is_told(account, fake, state, message):
    fake.states = [state]
    with pytest.raises(TikTokError) as failure:
        await account.outcome("v_pub_url~v2.1")
    assert (failure.value.message, failure.value.unclear) == (message, False)


async def test_a_post_that_stays_in_the_works_is_left_open(account, fake):
    fake.states = ["PROCESSING_DOWNLOAD"]
    with pytest.raises(TikTokError, match="still processing the post after 30 min") as failure:
        await account.outcome("v_pub_url~v2.1")
    assert failure.value.unclear is True
    fake.answer("status", refusal(40105))
    with pytest.raises(TikTokError, match="The consent is no longer valid") as failure:
        await account.outcome("v_pub_url~v2.1")
    assert failure.value.unclear is True


async def test_the_id_of_a_post_can_take_a_while(account, fake):
    fake.states, fake.asked_in_vain = ["PUBLISH_COMPLETE"], 3
    assert await account.outcome("v_pub_url~v2.1") is None
    assert await account.post_id("v_pub_url~v2.1", (5.0, 10.0)) == POST_ID
    assert fake.slept == [0.0, 0.0, 5.0, 10.0]
    fake.asked_in_vain = 5
    assert await account.post_id("v_pub_url~v2.1") is None
    fake.answer("status", refusal(40002))
    assert await account.post_id("v_pub_url~v2.1") is None


async def test_a_post_has_an_address_and_numbers(account, fake):
    assert await account.permalink(POST_ID) == ADDRESS
    numbers = Numbers(views=1231, reach=154, likes=10, comments=2, shares=0, saves=3)
    assert await account.numbers(POST_ID) == numbers
    assert await account.permalink("1") is None
    fake.answer("posts", refusal(40002))
    assert await account.permalink(POST_ID) is None
    with pytest.raises(TikTokError, match="TikTok tells no numbers of this post."):
        await account.numbers("1")


@pytest.fixture
def ready(with_apps, no_delays, fake_assets):
    agree(with_apps, "tiktok")
    return with_apps


def film_of(**changes):
    return post_of(channels=["tiktok"], media=(VIDEO,), **changes)


def target_of(config):
    with stored(config) as store:
        return store.post("acme", "po_1").target("tiktok")


async def test_a_video_is_out_once_tiktok_has_processed_it(ready, clock, fake, caplog):
    caplog.set_level(logging.INFO)
    fake.asked_in_vain = 2
    store_post(ready, film_of(cover=COVER, first_comment="Read more"))
    arrived, go_on = fake.hold("status")
    async with running(ready, clock) as client:
        await arrived.wait()
        waiting = target_of(ready)
        go_on.set()
        await settled(client)
    assert (waiting.status, waiting.committed_at) == ("publishing", NOW)
    assert (waiting.container_id, waiting.published_id) == ("v_pub_url~v2.1", None)
    target = target_of(ready)
    assert (target.status, target.published_id) == ("published", POST_ID)
    assert (target.permalink, target.owed) == (ADDRESS, ())
    assert (target.cover_status, target.comment_status) == (None, None)
    assert "Published tenant=acme channel=tiktok post=po_1" in caplog.messages
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("answer", "status"), [(LOST, "unknown"), (refusal(40002, "Invalid caption"), "failed")]
)
async def test_the_request_that_publishes_is_never_repeated(ready, clock, fake, answer, status):
    fake.answer("video", answer)
    store_post(ready, film_of())
    for _ in range(2):
        async with running(ready, clock) as client:
            await settled(client)
            client.app.state.scheduler.tick()
            await settled(client)
    target = target_of(ready)
    assert (target.status, fake.kinds.count("video")) == (status, 1)
    assert target.error.endswith(MAYBE_OUT) is (status == "unknown")
    assert "status" not in fake.kinds


@pytest.mark.parametrize(
    ("container_id", "states", "status"),
    [
        ("v_pub_url~v2.9", ["PUBLISH_COMPLETE"], "published"),
        ("v_pub_url~v2.9", ["FAILED video_pull_failed"], "failed"),
        ("v_pub_url~v2.9", ["PROCESSING_DOWNLOAD"], "unknown"),
        (None, ["PUBLISH_COMPLETE"], "unknown"),
    ],
)
async def test_after_a_crash_tiktok_is_asked_if_there_is_an_id(
    ready, clock, fake, container_id, states, status
):
    fake.states = states
    sent = {"status": "publishing", "committed_at": NOW - 60, "container_id": container_id}
    store_post(ready, film_of(publish_at=NOW - 60), tiktok=sent)
    async with running(ready, clock) as client:
        await settled(client)
    assert target_of(ready).status == status
    assert set(fake.kinds) <= (set() if container_id is None else {"status", "posts"})


async def test_after_a_crash_nobody_can_ask_without_the_account(ready, clock, fake):
    sent = {"status": "publishing", "committed_at": NOW - 60, "container_id": "v_pub_url~v2.9"}
    store_post(ready, film_of(publish_at=NOW - 60), tiktok=sent)
    with stored(ready) as store:
        store.withdraw("acme", "tiktok")
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert (target.status, fake.calls) == ("unknown", [])
    assert target.error == f"The service stopped while it published. {MAYBE_OUT}"


async def test_an_id_that_comes_late_is_asked_for_with_the_numbers(ready, clock, fake):
    fake.asked_in_vain = 100
    store_post(ready, film_of())
    async with running(ready, clock) as client:
        await settled(client)
        target = target_of(ready)
        assert (target.status, target.published_id, target.permalink) == ("published", None, None)

        async def ask():
            answer = await client.get("/v1/posts/po_1/insights", headers=bearer("acme-key"))
            return answer.json()["insights"]["targets"][0]

        numbers = await ask()
        expected = "TikTok does not tell the id of the post yet, so there are no numbers."
        assert (numbers["error"], numbers["views"]) == (expected, None)
        fake.asked_in_vain = 0
        numbers = await ask()
        assert (numbers["error"], numbers["views"], numbers["saves"]) == (None, 1231, 3)
    target = target_of(ready)
    assert (target.published_id, target.permalink) == (POST_ID, ADDRESS)


async def test_a_post_that_not_everyone_sees_has_no_numbers(ready, clock, fake):
    fake.asked_in_vain = 100
    picture = Medium("https://files.example/o/acme/1/card.png", KEPT, NOW + DAY, jpeg_url="x.jpg")
    options = TikTokOptions(privacy="private")
    store_post(ready, post_of(channels=["tiktok"], media=(picture,), tiktok=options))
    async with running(ready, clock) as client:
        await settled(client)
        answer = await client.get("/v1/posts/po_1/insights", headers=bearer("acme-key"))
    assert target_of(ready).status == "published"
    assert fake.bodies("photo")[0]["photo_images"] == ["x.jpg"]
    assert fake.kinds.count("status") == 2
    expected = "TikTok tells numbers of public posts only."
    assert answer.json()["insights"]["targets"][0]["error"] == expected


async def test_the_channel_says_what_the_account_may_publish(ready, clock, fake):
    fake.settings["duet_disabled"] = True
    async with running(ready, clock) as client:
        path = "/v1/channels/tiktok"
        answer = await client.get(path, headers=bearer("acme-key"))
        assert answer.json() == {
            "ok": True,
            "channel": {
                "channel": "tiktok",
                "id": OPEN_ID,
                "name": "acme",
                "privacy": ["public", "friends", "private"],
                "comments": True,
                "duet": False,
                "stitch": True,
                "max_seconds": 600,
            },
        }
        fake.answer("settings", refusal(40105))
        failed = await client.get(path, headers=bearer("acme-key"))
        assert (failed.status_code, failed.json()["ok"]) == (502, False)
        assert "The consent is no longer valid." in failed.json()["error"]
        missing = await client.get(path, headers=bearer("studio-key"))
        expected = "TikTok is not connected for this tenant."
        assert (missing.status_code, missing.json()["error"]) == (404, expected)

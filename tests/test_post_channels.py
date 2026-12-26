from datetime import UTC, datetime

import pytest

from tests.conftest import HOUR, NOW, agree, bearer, connect, running, settled, stored
from tests.fake_assets import FakeAssets

pytestmark = pytest.mark.usefixtures("no_delays")

ACME = bearer("acme-key")
OUTPUTS = "https://files.example/o/acme/11111111111111111111111111111111"
CARD, SECOND_CARD = f"{OUTPUTS}/card_4x5_1.png", f"{OUTPUTS}/card_4x5_2.png"
FILM, PDF = f"{OUTPUTS}/video_1.mp4", f"{OUTPUTS}/document_4x5_1.pdf"
LATER = datetime.fromtimestamp(NOW + HOUR, UTC).isoformat()
EVERYWHERE = ["instagram", "facebook", "tiktok", "youtube", "linkedin"]
TIKTOK = {
    "privacy": "public",
    "comments": True,
    "duet": True,
    "stitch": True,
    "own_brand": False,
    "paid_partnership": False,
    "cover_at": None,
}
YOUTUBE = {"title": "", "privacy": "public", "made_for_kids": False}


@pytest.fixture
async def client(with_apps, clock, fake, fake_assets, platforms):
    connect(with_apps, "acme")
    for channel in ("tiktok", "youtube", "linkedin"):
        agree(with_apps, channel)
    async with running(with_apps, clock) as opened:
        yield opened


def draft(channels, media=(FILM,), **changes):
    body = {"text": "Hello", "channels": channels, "media": list(media), "publish_at": LATER}
    return {name: value for name, value in (body | changes).items() if value is not ...}


async def create(client, channels, media=(FILM,), **changes):
    response = await client.post("/v1/posts", json=draft(channels, media, **changes), headers=ACME)
    assert response.status_code == 201, response.text
    return response.json()["post"]


async def change(client, post, status=200, **changes):
    response = await client.patch(f"/v1/posts/{post['id']}", json=changes, headers=ACME)
    assert response.status_code == status, response.text
    return response.json()["post"] if status == 200 else response.json()["error"]


async def test_a_video_goes_to_every_channel_in_one_post(client, platforms, fake):
    post = await create(
        client,
        EVERYWHERE,
        cover=CARD,
        ai_generated=True,
        first_comment="Read more",
        place_id="42",
        collaborators=["partner"],
        tiktok={"stitch": False, "own_brand": True, "cover_at": 1.5},
        youtube={"title": " The title ", "privacy": "unlisted"},
        publish_at=...,
    )
    assert post["tiktok"] == TIKTOK | {"stitch": False, "own_brand": True, "cover_at": 1.5}
    assert post["youtube"] == YOUTUBE | {"title": "The title", "privacy": "unlisted"}
    await settled(client)
    done = (await client.get(f"/v1/posts/{post['id']}", headers=ACME)).json()["post"]
    assert {target["channel"]: target["status"] for target in done["targets"]} == dict.fromkeys(
        EVERYWHERE, "published"
    )
    assert [target["channel"] for target in done["targets"]] == EVERYWHERE
    comments = {target["channel"]: target["comment"] is not None for target in done["targets"]}
    assert comments == dict.fromkeys(EVERYWHERE, True) | {"tiktok": False}
    covers = {target["channel"]: target["cover"] is not None for target in done["targets"]}
    assert covers == dict.fromkeys(EVERYWHERE, False) | {"facebook": True, "youtube": True}
    about = platforms.tiktok.bodies("video")[0]["post_info"]
    assert (about["is_ai_generated"], about["is_brand_organic"]) == (True, True)
    assert platforms.youtube.bodies("start")[0]["status"]["containsSyntheticMedia"] is True


async def test_settings_belong_to_the_channels_of_the_post(client):
    post = await create(client, ["instagram", "youtube"])
    assert (post["tiktok"], post["youtube"]) == (None, YOUTUBE)
    post = await change(client, post, channels=["instagram", "tiktok"])
    assert (post["tiktok"], post["youtube"]) == (TIKTOK, None)
    # They are given as a whole, and an answer can be sent back as it is.
    post = await change(client, post, tiktok={"duet": False})
    post = await change(client, post, tiktok={"comments": False})
    assert post["tiktok"] == TIKTOK | {"comments": False}
    assert await change(client, post, tiktok=post["tiktok"]) == post
    # Without a word about them they stay.
    post = await change(client, post, channels=["tiktok", "youtube"], text="Better")
    assert (post["tiktok"], post["youtube"]) == (TIKTOK | {"comments": False}, YOUTUBE)
    error = await change(client, post, 400, channels=["instagram"], youtube={"title": "x"})
    expected = "youtube: These are settings for YouTube, and the post does not go there."
    assert error == expected


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            draft(["instagram"], tiktok={}),
            "tiktok: These are settings for TikTok, and the post does not go there.",
        ),
        (draft(["tiktok"], tiktok=None), "tiktok: Input should be a valid dictionary or object"),
        (draft(["tiktok"], tiktok={"privacy": "all"}), "tiktok.privacy: Input should be 'public',"),
        (draft(["tiktok"], tiktok={"public": True}), "tiktok.public: Extra inputs are not permit"),
        (draft(["tiktok"], tiktok={"cover_at": -1}), "tiktok.cover_at: Input should be greater t"),
        (
            draft(["tiktok"], tiktok={"privacy": "friends"}),
            'tiktok.privacy: A video can only be "public" there. TikTok lets no app choose for '
            "one.",
        ),
        (
            draft(["tiktok"], [CARD], tiktok={"privacy": "private", "paid_partnership": True}),
            "tiktok.paid_partnership: TikTok does not take one in a private post.",
        ),
        (
            draft(["tiktok"], [CARD], tiktok={"cover_at": 1}),
            "tiktok.cover_at: Only a video has a cover.",
        ),
        (
            draft(["tiktok"], text="🙂" * 1101),
            "text: TikTok takes at most 2200 characters with a video, and by its count this text "
            "has 2202.",
        ),
        (
            draft(["tiktok"], [CARD], text="x" * 4001),
            "text: TikTok takes at most 4000 characters with images, and this text has 4001.",
        ),
        (
            draft(["youtube"], [CARD]),
            "media: YouTube takes a video only, and this post shows images.",
        ),
        (
            draft(["youtube"], youtube={"title": "x" * 101}),
            "youtube.title: YouTube takes at most 100 characters, and this one has 101.",
        ),
        (
            draft(["youtube"], text=f"{'x' * 101}\nThe rest"),
            "youtube.title: YouTube takes at most 100 characters, and the first line of the text, "
            "which stands in for it, has 101.",
        ),
        (
            draft(["youtube"], youtube={"title": "a < b"}),
            "youtube.title: YouTube takes one line without < and >.",
        ),
        (
            draft(["youtube"], youtube={"title": "One\nTwo"}),
            "youtube.title: YouTube takes one line without < and >.",
        ),
        (draft(["youtube"], text="a > b"), "text: YouTube takes no text with < or >."),
        (
            draft(["youtube"], text=f"Title\n{'ä' * 2498}"),
            "text: YouTube takes at most 5000 bytes, and by its count this text has 5002.",
        ),
        (
            draft(["linkedin"], text="x" * 3001),
            "text: LinkedIn takes at most 3000 characters, and this text has 3001.",
        ),
        (
            draft(["instagram", "linkedin"], first_comment="🙂" * 626),
            "first_comment: LinkedIn takes at most 1250 characters, and by its count this text has "
            "1252.",
        ),
        (
            draft(["linkedin"], [CARD, SECOND_CARD]),
            "media: LinkedIn takes one image. It shows a carousel as a PDF, in a post of its own "
            "that goes to LinkedIn alone.",
        ),
        (
            draft(["instagram", "linkedin"], [PDF]),
            "media: Only LinkedIn takes a PDF, so such a post can go nowhere else.",
        ),
        (draft(["linkedin"], [PDF, CARD]), "media: A post with a PDF shows nothing else."),
        (
            draft(["linkedin"], [PDF], alt_texts=["A page"]),
            "alt_texts: Only images have them, and this post shows a PDF.",
        ),
        (
            draft(["linkedin"], [PDF], cover=CARD),
            "cover: Only a video has one, and this post shows a PDF. An empty text removes it.",
        ),
        (
            draft(["linkedin"], ai_generated=True),
            "ai_generated: Only Instagram, Facebook, TikTok and YouTube take this, and the post "
            "does not go there.",
        ),
        (
            draft(["youtube", "linkedin"], place_id="42"),
            "place_id: Only Instagram and Facebook take this, and the post does not go there.",
        ),
        (
            draft(["tiktok"], [CARD], alt_texts=["A card"]),
            "alt_texts: Only Instagram, Facebook and LinkedIn take this, and the post does not go "
            "there.",
        ),
        (
            draft(["tiktok", "youtube"], first_comment="x", youtube={"made_for_kids": True}),
            "first_comment: TikTok takes none, and YouTube none on a video that is private or made "
            "for kids. The post goes nowhere else.",
        ),
    ],
)
async def test_what_a_channel_does_not_take_is_refused_with_a_sentence(
    client, fake_assets, body, message
):
    response = await client.post("/v1/posts", json=body, headers=ACME)
    assert response.status_code == 400
    assert response.json()["error"].startswith(message)
    assert fake_assets.calls == []


@pytest.mark.parametrize(
    "body",
    [
        draft(["tiktok"], text="x" * 2200),
        draft(["tiktok"], [CARD] * 20, text="x" * 4000, tiktok={"privacy": "followers"}),
        draft(["youtube"], text=f"{'x' * 100}\n{'ä' * 2449}x"),
        draft(["youtube"], text=f"{'x' * 101}\nThe rest", youtube={"title": "Short"}),
        draft(["linkedin"], text="x" * 3000, first_comment="x" * 1250),
        draft(["linkedin"], [CARD], alt_texts=["A card"]),
        # What a channel has no use for is left out there, as long as another one takes it.
        draft(["instagram", "linkedin"], ai_generated=True, place_id="42"),
        draft(["tiktok", "youtube"], first_comment="Read more"),
    ],
)
async def test_what_just_fits_is_taken(client, body):
    response = await client.post("/v1/posts", json=body, headers=ACME)
    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    ("channel", "facts", "message"),
    [
        ("tiktok", {"seconds": 600}, None),
        ("tiktok", {"width": 2000, "height": 360}, None),
        (
            "tiktok",
            {"seconds": 600.5},
            "media: TikTok takes a video of at most 600 seconds, and this one has 600.5. It can go "
            "to another channel.",
        ),
        (
            "tiktok",
            {"width": 640, "height": 358},
            "media: TikTok takes a video of at least 360 pixels on the shorter side, and this one "
            "has 640 x 358 pixels. It can go to another channel.",
        ),
        ("linkedin", {"width": 1080, "height": 2592}, None),
        (
            "linkedin",
            {"width": 1080, "height": 2600},
            "media: LinkedIn takes a video from 1:2.4 to 2.4:1 only, and this one has 1080 x 2600 "
            "pixels. It can go to another channel.",
        ),
        ("youtube", {"seconds": 900, "width": 300, "height": 1000}, None),
    ],
)
async def test_the_limits_of_a_channel_for_videos(client, fake_assets, channel, facts, message):
    fake_assets.video |= facts
    response = await client.post("/v1/posts", json=draft([channel]), headers=ACME)
    assert response.status_code == (201 if message is None else 400)
    assert message is None or response.json()["error"] == message
    # Another channel takes it, and a change must not get around the limit either.
    post = await create(client, ["instagram"], text="Another text")
    changed = await client.patch(
        f"/v1/posts/{post['id']}", json={"channels": [channel]}, headers=ACME
    )
    assert changed.status_code == (200 if message is None else 400)


async def test_a_cover_lies_within_the_video(client, fake_assets):
    fake_assets.video["seconds"] = 12.5
    await create(client, ["tiktok"], tiktok={"cover_at": 12.5})
    body = draft(["tiktok"], text="Another text", tiktok={"cover_at": 12.6})
    response = await client.post("/v1/posts", json=body, headers=ACME)
    expected = "tiktok.cover_at: The video ends after 12.5 seconds."
    assert (response.status_code, response.json()["error"]) == (400, expected)


async def test_images_are_kept_as_jpeg_for_tiktok_only(client, fake_assets, platforms):
    post = await create(client, ["instagram", "tiktok"], [CARD, SECOND_CARD])
    assert [call.jpeg for call in fake_assets.calls] == [True, True]
    # The answer names the copies that everyone else gets.
    assert post["media"] == [FakeAssets.url_of("acme", url) for url in (CARD, SECOND_CARD)]
    fake_assets.calls.clear()
    await create(client, ["instagram"], [CARD])
    await create(client, ["tiktok"], [FILM], cover=CARD)
    assert [call.jpeg for call in fake_assets.calls] == [False, False, False]
    assert all(b"jpeg" not in request.content for request in fake_assets.requests[2:])

    now = datetime.fromtimestamp(NOW, UTC).isoformat()
    await change(client, post, publish_at=now)
    await settled(client)
    sent = platforms.tiktok.bodies("photo")[0]["photo_images"]
    assert sent == [FakeAssets.jpeg_of(url) for url in post["media"]]


async def test_images_get_their_jpeg_when_tiktok_comes_later(client, fake_assets, with_apps):
    post = await create(client, ["instagram"], [CARD])
    fake_assets.calls.clear()
    post = await change(client, post, channels=["instagram", "tiktok"])
    assert [(call.url, call.jpeg) for call in fake_assets.calls] == [(CARD, True)]
    fake_assets.calls.clear()
    await change(client, post, text="Better", media=post["media"])
    assert [(call.url, call.jpeg) for call in fake_assets.calls] == [(CARD, True)]
    fake_assets.calls.clear()
    await change(client, post, text="Best")
    assert fake_assets.calls == []
    with stored(with_apps) as store:
        (medium,) = store.post("acme", post["id"]).media
    assert medium.jpeg_url == FakeAssets.jpeg_of(medium.url)


async def test_without_jpeg_copies_tiktok_gets_no_images(client, fake_assets):
    fake_assets.knows_jpeg = False
    expected = (
        "media: TikTok takes no PNG, and contentgun-assets does not make JPEG copies yet. Leave "
        "tiktok out, or give a video."
    )
    response = await client.post("/v1/posts", json=draft(["tiktok"], [CARD]), headers=ACME)
    assert (response.status_code, response.json()["error"]) == (400, expected)
    post = await create(client, ["instagram"], [CARD])
    assert await change(client, post, 400, channels=["tiktok"]) == expected
    await create(client, ["tiktok"], [FILM])


async def test_a_pdf_goes_to_linkedin_alone(client, fake_assets, platforms):
    post = await create(client, ["linkedin"], [PDF], publish_at=...)
    assert post["media"] == [FakeAssets.url_of("acme", PDF)]
    await settled(client)
    media = platforms.linkedin.bodies("post")[0]["content"]["media"]
    assert media == {"id": "urn:li:document:1", "title": "Hello"}
    planned = await create(client, ["linkedin"], [PDF], text="Another text")
    error = await change(client, planned, 400, channels=["linkedin", "facebook"])
    assert error.startswith("media: Only LinkedIn takes a PDF")


@pytest.mark.parametrize(
    ("channel", "name"), [("tiktok", "TikTok"), ("youtube", "YouTube"), ("linkedin", "LinkedIn")]
)
async def test_a_channel_must_be_connected(client, channel, name):
    response = await client.post("/v1/posts", json=draft([channel]), headers=bearer("studio-key"))
    expected = f"channels: {name} is not connected for this tenant."
    assert (response.status_code, response.json()["error"]) == (400, expected)

import asyncio
import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import channel, youtube
from app.channel import (
    ChannelError,
    Content,
    NoAccount,
    NotAgreed,
    Numbers,
    SignIn,
    Tokens,
    Video,
    YouTubeOptions,
)
from app.insights import NO_VIDEO
from app.scheduler import MAYBE_OUT, MAYBE_THERE
from app.youtube import GRAIN, MOST_GRAINS, ConsentEnded, YouTubeError, parts_of
from tests.conftest import (
    COVER,
    NOW,
    VIDEO,
    agree,
    bearer,
    post_of,
    running,
    settled,
    store_post,
    stored,
)
from tests.fake_youtube import CHANNEL_ID, SESSION, refusal

TOKEN = "ya29.token-of-the-test-suite"
REDIRECT = "https://api.example/connect/youtube/"
FILM = Video("https://files.example/p/acme/1/video.mp4", "https://files.example/p/acme/2/a.png", 42)
TEXT = "A film\n\nAnd what it shows"
LOST = httpx.ReadTimeout("no answer")
UNREACHED = httpx.ConnectError("no route")


def bytes_of(size):
    return (bytes(range(256)) * (size // 256 + 1))[:size]


# Three parts: two of 32 grains, and a last one with the rest.
DATA = bytes_of(2 * MOST_GRAINS * GRAIN + 1000)
PART = MOST_GRAINS * GRAIN
LAST = 2 * PART


@pytest.fixture
def fake(platforms):
    platforms.storage.files[FILM.url] = DATA
    return platforms.youtube


@pytest.fixture
async def app(fake):
    async with channel.new_client() as client:
        yield youtube.App(
            client,
            client_id="the-id",
            secret="the-secret",
            redirect_url=REDIRECT,
            clock=lambda: NOW,
            sleep=fake.sleep,
        )


@pytest.fixture
def account(app):
    return app.account(CHANNEL_ID, TOKEN)


def content_of(text=TEXT, ai_generated=False, **options):
    youtube_options = YouTubeOptions(**options)
    return Content(text, video=FILM, ai_generated=ai_generated, youtube=youtube_options)


def test_the_owner_agrees_to_all_that_the_service_needs(app):
    address = urlsplit(app.consent_url("the-state"))
    assert f"{address.scheme}://{address.netloc}{address.path}" == youtube.CONSENT_URL
    assert parse_qs(address.query) == {
        "client_id": ["the-id"],
        "redirect_uri": [REDIRECT],
        "response_type": ["code"],
        "scope": [
            "https://www.googleapis.com/auth/youtube.force-ssl "
            "https://www.googleapis.com/auth/yt-analytics.readonly"
        ],
        "state": ["the-state"],
        "access_type": ["offline"],
        "prompt": ["consent select_account"],
    }


async def test_a_code_is_worth_the_channel_and_its_tokens(app, fake):
    tokens = Tokens("ya29.1", NOW + 3599, "1//refresh", None)
    assert await app.sign_in("the-code") == SignIn(CHANNEL_ID, "Acme Films", tokens)
    assert fake.bodies("token") == [
        {
            "client_id": "the-id",
            "client_secret": "the-secret",
            "grant_type": "authorization_code",
            "code": "the-code",
            "redirect_uri": REDIRECT,
        }
    ]
    assert fake.calls[-1].request.headers["authorization"] == "Bearer ya29.1"


async def test_who_leaves_out_a_permission_has_not_agreed(app, fake):
    fake.scope = "https://www.googleapis.com/auth/yt-analytics.readonly"
    with pytest.raises(NotAgreed, match="The consent lacks youtube.force-ssl."):
        await app.sign_in("the-code")


async def test_a_google_account_can_be_without_a_channel(app, fake):
    fake.channels = []
    with pytest.raises(NoAccount):
        await app.sign_in("the-code")
    fake.answer("channels", refusal(401, "youtubeSignupRequired"))
    with pytest.raises(NoAccount, match="The Google account has no YouTube channel."):
        await app.sign_in("the-code")


async def test_the_refresh_token_stays_the_same(app, fake):
    before = Tokens("ya29.0", NOW, "1//refresh", NOW + 7 * 24 * 3600)
    renewed = Tokens("ya29.1", NOW + 3599, "1//refresh", NOW + 7 * 24 * 3600)
    assert await app.renew(before) == renewed
    assert fake.bodies("refresh")[0]["grant_type"] == "refresh_token"
    await app.revoke(before)
    assert fake.bodies("revoke") == [{"token": "1//refresh"}]


def oauth_refusal(**error):
    return httpx.Response(400, json=error)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            oauth_refusal(error="invalid_grant", error_description="Token has been expired."),
            "YouTube rejected the request (HTTP 400, invalid_grant): The consent is no longer "
            "valid. Connect the account again.",
        ),
        (
            oauth_refusal(error="invalid_grant", error_subtype="invalid_rapt"),
            "YouTube rejected the request (HTTP 400, invalid_rapt): A rule of the account's Google "
            "Workspace has ended the consent. Connect the account again.",
        ),
        (
            oauth_refusal(error="invalid_client", error_description="Bad secret the-secret"),
            "YouTube rejected the request (HTTP 400, invalid_client): Bad secret [redacted].",
        ),
    ],
)
async def test_a_consent_that_google_no_longer_takes_is_told(app, fake, answer, message):
    fake.answer("refresh", answer)
    with pytest.raises(YouTubeError) as failure:
        await app.renew(Tokens("ya29.0", NOW, "1//refresh"))
    assert (failure.value.message, failure.value.temporary) == (message, False)
    assert isinstance(failure.value, ConsentEnded) is ("invalid_client" not in message)


DAILY = "Quota exceeded for quota metric 'Queries' and limit 'defaultPerDayPerProject' of service"


@pytest.mark.parametrize(
    ("answer", "message", "temporary", "unclear"),
    [
        (
            refusal(403, "quotaExceeded"),
            "YouTube rejected the request (HTTP 403, quotaExceeded): ContentGun has reached its "
            "limit at YouTube for today.",
            False,
            False,
        ),
        (
            refusal(429, "rateLimitExceeded", DAILY),
            "YouTube rejected the request (HTTP 429, quotaExceeded): ContentGun has reached its "
            "limit at YouTube for today.",
            False,
            False,
        ),
        (
            refusal(403, "rateLimitExceeded", "Slow down"),
            "YouTube rejected the request (HTTP 403, rateLimitExceeded): Slow down.",
            True,
            False,
        ),
        (
            refusal(400, "invalidTitle", f"Bad {TOKEN} at https://a.example/b"),
            "YouTube rejected the request (HTTP 400, invalidTitle): Bad [redacted] at [redacted].",
            False,
            False,
        ),
        (
            httpx.Response(401, json={}),
            "YouTube rejected the request (HTTP 401): The consent is no longer valid. Connect the "
            "account again.",
            False,
            False,
        ),
        (httpx.Response(503, text="<html>"), "YouTube failed (HTTP 503).", True, True),
        (LOST, "YouTube did not answer in time.", True, True),
        (UNREACHED, "YouTube could not be reached.", True, False),
    ],
)
async def test_a_failure_is_told_in_a_sentence(account, fake, answer, message, temporary, unclear):
    fake.answer("video", answer)
    with pytest.raises(YouTubeError) as failure:
        await account.numbers("video-1")
    error = failure.value
    assert (error.message, error.temporary, error.unclear) == (message, temporary, unclear)


@pytest.mark.parametrize(
    "size",
    [
        1,
        1000,
        GRAIN,
        GRAIN + 1,
        5 * GRAIN,
        MOST_GRAINS * GRAIN,
        MOST_GRAINS * GRAIN + 1,
        33 * GRAIN,
        37 * GRAIN + 5,
        300 * 1024 * 1024,
        123_456_789,
    ],
)
def test_the_parts_fit_youtube_and_the_last_one_is_short(size):
    part, last = parts_of(size)
    assert part % GRAIN == 0 and GRAIN <= part <= MOST_GRAINS * GRAIN
    assert last % part == 0 and 0 < size - last <= part
    # The last one is a quarter of a part at most, unless there are few to choose from.
    if size > 4 * MOST_GRAINS * GRAIN:
        assert size - last <= part / 4


async def test_a_video_is_not_there_before_its_last_part(account, fake, platforms):
    prepared = await account.prepare(content_of(title="The title", privacy="unlisted"))
    assert (prepared.settles_later, prepared.container_id) == (True, None)
    assert (fake.videos, fake.sessions) == ({}, {f"{SESSION}1": DATA[:LAST]})
    assert fake.bodies("part") == [(0, PART - 1, len(DATA)), (PART, LAST - 1, len(DATA))]

    assert await account.publish(prepared) == "video-1"
    assert fake.videos == {"video-1": DATA}
    assert fake.bodies("part")[-1] == (LAST, len(DATA) - 1, len(DATA))
    ranges = ["bytes=0-0", f"bytes=0-{PART - 1}", f"bytes={PART}-{LAST - 1}"]
    assert platforms.storage.bodies("part") == [*ranges, f"bytes={LAST}-{len(DATA) - 1}"]
    assert "file" not in platforms.storage.kinds
    started = fake.calls[0]
    assert started.request.headers["x-upload-content-length"] == str(len(DATA))
    assert started.request.headers["x-upload-content-type"] == "video/mp4"
    assert started.body == {
        "uploadType": "resumable",
        "part": "snippet,status",
        "snippet": {"title": "The title", "description": TEXT},
        "status": {
            "privacyStatus": "unlisted",
            "selfDeclaredMadeForKids": False,
            "containsSyntheticMedia": False,
        },
    }
    assert {call.request.headers["authorization"] for call in fake.calls} == {f"Bearer {TOKEN}"}


async def test_the_first_line_of_the_text_is_the_title_without_one(account, fake):
    await account.prepare(content_of(ai_generated=True, made_for_kids=True))
    assert fake.calls[0].body["snippet"]["title"] == "A film"
    assert fake.calls[0].body["status"] == {
        "privacyStatus": "public",
        "selfDeclaredMadeForKids": True,
        "containsSyntheticMedia": True,
    }


@pytest.mark.parametrize("size", [1, 1000, GRAIN])
async def test_a_short_video_is_its_own_last_part(account, fake, platforms, size):
    platforms.storage.files[FILM.url] = bytes_of(size)
    prepared = await account.prepare(content_of())
    assert "part" not in fake.kinds
    assert await account.publish(prepared) == "video-1"
    assert fake.bodies("part") == [(0, size - 1, size)]
    assert fake.videos == {"video-1": bytes_of(size)}


async def test_an_upload_goes_on_where_it_broke_off(account, fake, platforms):
    # Of the first part YouTube got everything, and of the second one only a piece.
    fake.lose("part")
    fake.answer("ask", LOST)
    prepared = await account.prepare(content_of())
    assert fake.kinds == ["start", "part", "ask", "ask", "part"]
    assert fake.sessions == {f"{SESSION}1": DATA[:LAST]}
    assert await account.publish(prepared) == "video-1"
    assert fake.videos == {"video-1": DATA}


async def test_a_part_that_came_in_halves_is_filled_up(account, fake):
    half = PART // 2
    fake.answer("part", httpx.Response(308, headers={"Range": f"bytes=0-{half - 1}"}))
    arrived, go_on = fake.hold("part")

    async def take_half():
        await arrived.wait()
        fake.sessions[f"{SESSION}1"] = DATA[:half]
        go_on.set()

    taking = asyncio.create_task(take_half())
    prepared = await account.prepare(content_of())
    await taking
    assert fake.bodies("part")[:2] == [(0, PART - 1, len(DATA)), (half, PART - 1, len(DATA))]
    assert await account.publish(prepared) == "video-1"
    assert fake.videos == {"video-1": DATA}


async def test_an_upload_that_youtube_gave_up_starts_again(account, fake):
    fake.answer("part", httpx.Response(404))
    prepared = await account.prepare(content_of())
    assert prepared.path == f"{SESSION}2"
    assert fake.sessions == {f"{SESSION}1": b"", f"{SESSION}2": DATA[:LAST]}
    fake.answer("part", *[httpx.Response(410)] * 3)
    with pytest.raises(YouTubeError, match="HTTP 410"):
        await account.prepare(content_of())
    assert (fake.kinds.count("start"), fake.videos) == (5, {})


async def test_a_storage_without_parts_means_no_upload(account, fake, platforms):
    platforms.storage.answer("part", httpx.Response(200, content=DATA))
    with pytest.raises(ChannelError, match="does not deliver the file in parts"):
        await account.prepare(content_of())
    assert fake.calls == []


@pytest.mark.parametrize("times", [0, 2])
async def test_a_lost_answer_brings_no_second_video(account, fake, times):
    prepared = await account.prepare(content_of())
    fake.lose("part")
    fake.answer("ask", *[LOST] * times)
    assert await account.publish(prepared) == "video-1"
    assert fake.videos == {"video-1": DATA}
    assert fake.bodies("part").count((LAST, len(DATA) - 1, len(DATA))) == 1
    assert fake.kinds.count("ask") == times + 1


async def test_an_answer_without_an_id_is_asked_for_again(account, fake):
    prepared = await account.prepare(content_of())
    fake.sessions[prepared.path] = DATA
    fake.answer("part", httpx.Response(200, json={}))
    assert await account.publish(prepared) == "video-1"
    assert fake.kinds[-2:] == ["part", "ask"]


async def test_a_last_part_that_never_arrived_is_not_sent_again(account, fake):
    prepared = await account.prepare(content_of())
    fake.answer("part", LOST)
    with pytest.raises(YouTubeError, match="did not say whether it has the whole") as failure:
        await account.publish(prepared)
    assert failure.value.unclear is True
    assert (fake.kinds.count("part"), fake.kinds.count("ask"), fake.videos) == (3, 4, {})


async def test_a_refusal_of_the_last_part_is_clear(account, fake):
    prepared = await account.prepare(content_of())
    fake.answer("part", refusal(400, "invalidTitle"))
    with pytest.raises(YouTubeError, match="invalidTitle") as failure:
        await account.publish(prepared)
    assert (failure.value.unclear, "ask" in fake.kinds) == (False, False)

    fake.answer("part", LOST)
    fake.answer("ask", refusal(400, "uploadLimitExceeded"))
    with pytest.raises(YouTubeError, match="as many videos as it may for today") as failure:
        await account.publish(prepared)
    assert failure.value.unclear is False


async def test_a_video_is_asked_for_until_youtube_is_done_with_it(account, fake):
    fake.videos["video-1"] = DATA
    fake.answer("video", LOST)
    assert await account.outcome("video-1") == "video-1"
    assert fake.slept == [0.0, 5.0, 10.0]


@pytest.mark.parametrize(
    ("state", "message"),
    [
        (
            "rejected duplicate",
            "YouTube does not show the video (duplicate): The channel has this video already.",
        ),
        (
            "failed codec",
            "YouTube does not show the video (codec): YouTube cannot read the format of the video.",
        ),
        ("deleted", "YouTube does not show the video (no reason given)."),
    ],
)
async def test_the_reason_for_a_refused_video_is_told(account, fake, state, message):
    fake.videos["video-1"], fake.states = DATA, [state]
    with pytest.raises(YouTubeError) as failure:
        await account.outcome("video-1")
    assert (failure.value.message, failure.value.unclear) == (message, False)


async def test_a_video_that_stays_in_the_works_is_left_open(account, fake):
    fake.videos["video-1"], fake.states = DATA, ["uploaded"]
    with pytest.raises(YouTubeError, match="still processing the video after 30 min") as failure:
        await account.outcome("video-1")
    assert failure.value.unclear is True
    fake.answer("video", httpx.Response(401, json={}))
    with pytest.raises(YouTubeError, match="The consent is no longer valid") as failure:
        await account.outcome("video-1")
    assert failure.value.unclear is True


async def test_a_cover_goes_out_as_a_file(account, fake, platforms):
    await account.cover("video-1", FILM.cover_url)
    (call,) = fake.calls
    assert call.body == {"videoId": "video-1", "picture": b"the bytes of a picture"}
    assert call.request.headers["content-type"] == "image/png"
    assert "authorization" not in platforms.storage.calls[0].request.headers
    fake.answer("cover", refusal(403, "forbidden"))
    with pytest.raises(YouTubeError, match="only from a channel whose phone number is confirmed"):
        await account.cover("video-1", FILM.cover_url)


async def test_a_comment_is_sent_once(account, fake):
    await account.comment("video-1", "Read more")
    thread = {
        "channelId": CHANNEL_ID,
        "videoId": "video-1",
        "topLevelComment": {"snippet": {"textOriginal": "Read more"}},
    }
    assert fake.calls[-1].body == {"part": "snippet", "snippet": thread}
    fake.answer("comment", LOST)
    with pytest.raises(YouTubeError) as failure:
        await account.comment("video-1", "Read more")
    assert (failure.value.unclear, len(fake.calls)) == (True, 2)


async def test_the_numbers_come_as_text(account, fake):
    fake.videos["video-1"] = DATA
    assert await account.numbers("video-1") == Numbers(views=310, likes=14, comments=2)
    # Whoever hides the likes gets none told.
    del fake.statistics["likeCount"]
    assert await account.numbers("video-1") == Numbers(views=310, comments=2)
    with pytest.raises(YouTubeError, match="does not find the video any more"):
        await account.numbers("video-2")


async def test_many_videos_are_asked_for_in_groups(account, fake):
    video_ids = [f"video-{number}" for number in range(101)]
    fake.videos = dict.fromkeys(video_ids[1:], DATA)
    assert await account.existing(video_ids) == set(video_ids[1:])
    asked = [body["id"].split(",") for body in fake.bodies("video")]
    assert ([len(group) for group in asked], sum(asked, [])) == ([50, 50, 1], video_ids)
    assert await account.existing([]) == set()
    assert len(fake.calls) == 3


@pytest.mark.parametrize("content", [{"json": {}}, {"json": {"items": []}}, {"text": "<html>"}])
async def test_only_a_list_of_videos_says_that_one_is_gone(account, fake, content):
    fake.answer("video", httpx.Response(200, **content))
    with pytest.raises(YouTubeError, match="did not answer with a list of videos"):
        await account.existing(["video-1"])


@pytest.fixture
def ready(with_apps, no_delays, fake_assets, platforms):
    platforms.storage.files[VIDEO.url] = DATA
    agree(with_apps, "youtube")
    return with_apps


def film_of(**changes):
    return post_of(channels=["youtube"], media=(VIDEO,), **changes)


def target_of(config):
    with stored(config) as store:
        return store.post("acme", "po_1").target("youtube")


async def test_a_video_goes_out_with_its_cover_and_its_comment(ready, clock, fake, caplog):
    caplog.set_level(logging.DEBUG)
    store_post(ready, film_of(cover=COVER, first_comment="Read more"))
    async with running(ready, clock) as client:
        await settled(client)
        answer = await client.get("/v1/posts", headers=bearer("acme-key"))
    target = target_of(ready)
    assert (target.status, target.container_id) == ("published", "video-1")
    assert (target.published_id, target.owed) == ("video-1", ())
    assert target.permalink == "https://www.youtube.com/watch?v=video-1"
    assert (target.cover_status, target.comment_status) == ("published", "published")
    # The cover of a short gets lost if it comes before YouTube is done with the video.
    assert fake.kinds == ["start", "part", "part", "part", "video", "video", "cover", "comment"]
    assert "Published tenant=acme channel=youtube post=po_1" in caplog.messages

    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith(("app", "http"))
    )
    secrets = ("access-token-of", "refresh-token-of", "secret-of-the-app", "upload_id")
    for secret in (*secrets, "https://", "First line", "Read more"):
        assert secret not in logged
    assert not any(secret in answer.text for secret in secrets)


async def test_the_marker_is_stored_before_the_last_part(ready, clock, fake, platforms):
    # So short that its first part is the last one.
    platforms.storage.files[VIDEO.url] = DATA[:1000]
    store_post(ready, film_of())
    arrived, go_on = fake.hold("part")
    async with running(ready, clock) as client:
        await arrived.wait()
        target = target_of(ready)
        go_on.set()
        await settled(client)
    assert (target.status, target.committed_at, target.container_id) == ("publishing", NOW, None)
    assert target_of(ready).status == "published"


async def test_a_stop_during_the_upload_leaves_nothing_behind(ready, clock, fake):
    store_post(ready, film_of())
    arrived, go_on = fake.hold("part")
    async with running(ready, clock):
        await arrived.wait()
    assert (target_of(ready).committed_at, fake.videos) == (None, {})
    go_on.set()
    async with running(ready, clock) as client:
        await settled(client)
    assert target_of(ready).status == "published"
    assert fake.videos == {"video-2": DATA}


async def test_a_stop_does_not_wait_for_youtube_to_process_a_video(ready, clock, fake):
    store_post(ready, film_of(cover=COVER))
    arrived, go_on = fake.hold("video")
    async with running(ready, clock):
        await arrived.wait()
    target = target_of(ready)
    assert (target.status, target.container_id) == ("publishing", "video-1")
    go_on.set()
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert (target.status, target.cover_status) == ("published", "published")
    assert (fake.kinds.count("start"), fake.videos) == (1, {"video-1": DATA})


@pytest.mark.parametrize(
    ("container_id", "state", "status"),
    [
        ("video-9", "processed", "published"),
        ("video-9", "rejected copyright", "failed"),
        ("video-9", "uploaded", "unknown"),
        (None, "processed", "unknown"),
    ],
)
async def test_after_a_crash_youtube_is_asked_if_there_is_an_id(
    ready, clock, fake, container_id, state, status
):
    fake.videos["video-9"], fake.states = DATA, [state]
    sent = {"status": "publishing", "committed_at": NOW - 60, "container_id": container_id}
    store_post(ready, film_of(publish_at=NOW - 60), youtube=sent)
    async with running(ready, clock) as client:
        await settled(client)
    assert target_of(ready).status == status
    assert set(fake.kinds) == (set() if container_id is None else {"video"})


async def test_a_lost_answer_that_nobody_can_clear_up_stays_unknown(ready, clock, fake):
    fake.answer("part", httpx.Response(308, headers={"Range": f"bytes=0-{PART - 1}"}))
    fake.answer("part", httpx.Response(308, headers={"Range": f"bytes=0-{LAST - 1}"}), LOST)
    fake.answer("ask", *[LOST] * 4)
    store_post(ready, film_of(first_comment="Read more"))
    for _ in range(2):
        async with running(ready, clock) as client:
            await settled(client)
    target = target_of(ready)
    assert (target.status, target.comment_status) == ("unknown", None)
    assert target.error == f"YouTube did not say whether it has the whole video. {MAYBE_OUT}"
    assert (fake.kinds.count("part"), fake.kinds.count("start")) == (3, 1)


async def test_what_does_not_get_to_the_video_leaves_it_out(ready, clock, fake):
    fake.answer("cover", refusal(403, "forbidden"))
    fake.answer("comment", LOST)
    store_post(ready, film_of(cover=COVER, first_comment="Read more"))
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert (target.status, target.cover_status, target.comment_status) == (
        "published",
        "failed",
        "unknown",
    )
    assert "phone number is confirmed" in target.cover_error
    assert target.comment_error == f"YouTube did not answer in time. {MAYBE_THERE}"


async def test_a_consent_that_was_taken_back_fails_the_post(ready, clock, fake):
    agree(ready, "youtube", access_until=NOW + 60)
    fake.answer("refresh", oauth_refusal(error="invalid_grant"))
    store_post(ready, film_of())
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert target.status == "failed"
    assert target.error.endswith("The consent is no longer valid. Connect the account again.")
    assert fake.kinds == ["refresh"]


async def test_the_numbers_of_a_video_leave_out_what_youtube_does_not_count(ready, clock, fake):
    fake.videos["video-1"] = DATA
    out = {"status": "published", "published_id": "video-1", "published_at": NOW}
    store_post(ready, film_of(), youtube=out)
    async with running(ready, clock) as client:
        answer = await client.get("/v1/posts/po_1/insights", headers=bearer("acme-key"))
    assert answer.json()["insights"]["targets"] == [
        {
            "channel": "youtube",
            "views": 310,
            "reach": None,
            "likes": 14,
            "comments": 2,
            "shares": None,
            "saves": None,
            "error": None,
        }
    ]


async def test_a_video_that_was_forgotten_has_no_numbers(ready, clock, fake):
    store_post(ready, film_of(), youtube={"status": "published", "published_at": NOW})
    async with running(ready, clock) as client:
        answer = await client.get("/v1/posts/po_1/insights", headers=bearer("acme-key"))
    (numbers,) = answer.json()["insights"]["targets"]
    assert (numbers["views"], numbers["error"]) == (None, NO_VIDEO)
    assert fake.calls == []

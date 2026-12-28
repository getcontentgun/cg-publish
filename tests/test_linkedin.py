import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import channel, linkedin
from app.channel import Content, Image, NotAgreed, SignIn, Tokens, Video
from app.linkedin import LinkedInError, as_little_text
from app.scheduler import MAYBE_OUT, MAYBE_THERE
from tests.conftest import (
    COVER,
    DAY,
    HOUR,
    KEPT,
    NOW,
    UNTIL,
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
from tests.fake_linkedin import MEMBER, MEMBER_ID, PART_BYTES, POST, refusal

TOKEN = "AQX-token-of-the-test-suite"
REDIRECT = "https://api.example/connect/linkedin/"
FILM = Video("https://files.example/p/acme/1/video.mp4", "https://files.example/p/acme/2/a.png", 42)
PDF = "https://files.example/p/acme/3/document.pdf"
DATA = bytes(range(256)) * (PART_BYTES // 256) + b"and the rest of the film"
LOST = httpx.ReadTimeout("no answer")
UNREACHED = httpx.ConnectError("no route")
NOT_KNOWN_YET = refusal(400, "Unable to obtain activity urn:li:share:1")


@pytest.fixture
def fake(platforms):
    platforms.storage.files[FILM.url] = DATA
    return platforms.linkedin


@pytest.fixture
async def app(fake):
    async with channel.new_client() as client:
        yield linkedin.App(
            client,
            version="202611",
            client_id="the-id",
            secret="the-secret",
            redirect_url=REDIRECT,
            clock=lambda: NOW,
            sleep=fake.sleep,
        )


@pytest.fixture
def account(app):
    return app.account(MEMBER_ID, TOKEN)


def test_the_member_agrees_to_all_that_the_service_needs(app):
    address = urlsplit(app.consent_url("the-state"))
    assert f"{address.scheme}://{address.netloc}{address.path}" == linkedin.CONSENT_URL
    assert parse_qs(address.query) == {
        "response_type": ["code"],
        "client_id": ["the-id"],
        "redirect_uri": [REDIRECT],
        "state": ["the-state"],
        "scope": ["openid profile w_member_social"],
    }


@pytest.mark.parametrize(
    "scope", ["openid,profile,w_member_social", "profile w_member_social openid"]
)
async def test_a_code_is_worth_the_member_and_a_token_for_sixty_days(app, fake, scope):
    fake.scope = scope
    tokens = Tokens("AQX-access", NOW + 5183999, None, None)
    assert await app.sign_in("the-code") == SignIn(MEMBER_ID, "Ada Acme", tokens)
    assert fake.bodies("token") == [
        {
            "client_id": "the-id",
            "client_secret": "the-secret",
            "grant_type": "authorization_code",
            "code": "the-code",
            "redirect_uri": REDIRECT,
        }
    ]
    assert fake.calls[-1].request.headers["authorization"] == "Bearer AQX-access"


async def test_who_leaves_out_a_permission_has_not_agreed(app, fake):
    fake.scope = "openid,profile"
    with pytest.raises(NotAgreed, match="The consent lacks w_member_social."):
        await app.sign_in("the-code")


async def test_a_partner_can_renew_the_token(app, fake):
    before = Tokens("AQX-before", NOW, "AQX-refresh", NOW + 365 * DAY)
    renewed = Tokens("AQX-access", NOW + 5183999, "AQX-refresh", NOW + 365 * DAY)
    assert await app.renew(before) == renewed
    asked = fake.bodies("token")[0]
    assert (asked["grant_type"], asked["refresh_token"]) == ("refresh_token", "AQX-refresh")


async def test_only_the_member_can_end_the_consent(app, fake):
    with pytest.raises(LinkedInError, match="in the settings of their account only"):
        await app.revoke(Tokens("AQX-access", NOW))
    assert fake.calls == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Plain text, with a dot. And: more!", "Plain text, with a dot. And: more!"),
        ("a (b) [c] {d} <e>", r"a \(b\) \[c\] \{d\} \<e\>"),
        (
            "*bold* _it_ ~x~ a|b me@acme.example c:\\d",
            r"\*bold\* \_it\_ \~x\~ a\|b me\@acme.example c:\\d",
        ),
        ("New #work today", r"New {hashtag|\#|work} today"),
        (
            "#one #two_three\n#Grüße",
            "{hashtag|\\#|one} {hashtag|\\#|two\\_three}\n{hashtag|\\#|Grüße}",
        ),
        (
            "Number #1, a#b, https://a.example/#c ##d",
            r"Number \#1, a\#b, https://a.example/\#c \#\#d",
        ),
        ("(#work)", r"\({hashtag|\#|work}\)"),
    ],
)
def test_the_text_means_what_it_says(text, expected):
    assert as_little_text(text) == expected


async def test_an_image_goes_out_with_its_alt_text(account, fake, platforms):
    image = Image("https://files.example/p/1.png", "A red card")
    prepared = await account.prepare(Content("Hello (you)", (image,)))
    assert fake.kinds == ["begin", "upload"]
    assert fake.calls[0].path == "api.linkedin.com/rest/images?action=initializeUpload"
    assert fake.calls[0].body == {"initializeUploadRequest": {"owner": MEMBER}}
    assert fake.uploads == {"image": b"the bytes of a picture"}
    # LinkedIn does not tell a member when it is done with an image.
    assert fake.slept == [20.0]
    assert await account.publish(prepared) == POST
    assert fake.calls[-1].path == "api.linkedin.com/rest/posts"
    assert fake.calls[-1].body == {
        "author": MEMBER,
        "commentary": r"Hello \(you\)",
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "content": {"media": {"id": "urn:li:image:1", "altText": "A red card"}},
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    for call in (fake.calls[0], fake.calls[-1]):
        assert call.request.headers["linkedin-version"] == "202611"
        assert call.request.headers["x-restli-protocol-version"] == "2.0.0"
    assert {call.request.headers["authorization"] for call in fake.calls} == {f"Bearer {TOKEN}"}
    assert "authorization" not in platforms.storage.calls[0].request.headers


async def test_a_pdf_has_the_first_line_of_the_text_as_its_title(account, fake, platforms):
    platforms.storage.files[PDF] = b"%PDF-"
    content = Content(f"{'Five (5) tips ' * 10}\nAnd the rest", document_url=PDF)
    prepared = await account.prepare(content)
    assert fake.calls[0].path == "api.linkedin.com/rest/documents?action=initializeUpload"
    assert fake.uploads == {"document": b"%PDF-"}
    media = prepared.body["content"]["media"]
    assert media["id"] == "urn:li:document:1"
    assert media["title"] == ("Five (5) tips " * 10)[:100].strip()


async def test_a_video_goes_up_in_the_parts_that_linkedin_names(account, fake, platforms):
    fake.answer("upload", httpx.Response(503))
    prepared = await account.prepare(Content("A film", video=FILM))
    assert fake.bodies("begin") == [
        {
            "initializeUploadRequest": {
                "owner": MEMBER,
                "fileSizeBytes": len(DATA),
                "uploadCaptions": False,
                "uploadThumbnail": True,
            }
        }
    ]
    assert fake.uploads == {
        "video/part/0": DATA[:PART_BYTES],
        "video/part/1": b"and the rest of the film",
        "video/thumbnail": b"the bytes of a picture",
    }
    last = f"bytes={PART_BYTES}-{len(DATA) - 1}"
    assert platforms.storage.bodies("part")[-1] == last
    assert fake.bodies("finalize") == [
        {
            "finalizeUploadRequest": {
                "video": "urn:li:video:1",
                "uploadToken": "token-of-the-upload",
                "uploadedPartIds": ["/ambry/0", "/ambry/1"],
            }
        }
    ]
    assert prepared.body["content"] == {"media": {"id": "urn:li:video:1"}}
    assert fake.kinds[-3:] == ["finalize", "video", "video"]
    assert "post" not in fake.kinds


async def test_a_video_whose_status_stays_unknown_for_a_while_goes_out(account, fake):
    fake.answer("video", refusal(404), LOST)
    await account.prepare(Content("A film", video=FILM))
    assert fake.kinds.count("video") == 4


async def test_a_video_without_a_cover_asks_for_no_place_for_it(account, fake):
    await account.prepare(Content("A film", video=Video(FILM.url)))
    assert fake.bodies("begin")[0]["initializeUploadRequest"]["uploadThumbnail"] is False
    assert "video/thumbnail" not in fake.uploads


@pytest.mark.parametrize(
    ("states", "message"),
    [
        (
            ["PROCESSING_FAILED The codec is not supported"],
            "LinkedIn could not process the video: The codec is not supported.",
        ),
        (["PROCESSING_FAILED"], "LinkedIn could not process the video."),
        (["PROCESSING"], "LinkedIn was still processing the video after 30 minutes."),
    ],
)
async def test_a_video_that_does_not_get_ready_is_not_published(account, fake, states, message):
    fake.states = states
    with pytest.raises(LinkedInError) as failure:
        await account.prepare(Content("A film", video=FILM))
    assert (failure.value.message, failure.value.unclear) == (message, False)
    assert "post" not in fake.kinds


@pytest.mark.parametrize(
    ("answer", "message", "temporary", "unclear"),
    [
        (
            refusal(422, "Duplicate post is detected"),
            "LinkedIn rejected the request (HTTP 422): Duplicate post is detected.",
            False,
            False,
        ),
        (
            refusal(401, "The token used in the request has expired"),
            "LinkedIn rejected the request (HTTP 401): The consent is no longer valid. Connect the "
            "account again.",
            False,
            False,
        ),
        (
            refusal(426, "Requested version 20251101 is not active"),
            "LinkedIn rejected the request (HTTP 426): LinkedIn no longer has the version of its "
            "API that LINKEDIN_API_VERSION names.",
            False,
            False,
        ),
        (
            refusal(403, f"No access for {TOKEN} to https://a.example/b"),
            "LinkedIn rejected the request (HTTP 403): No access for [redacted] to [redacted].",
            False,
            False,
        ),
        (httpx.Response(429), "LinkedIn rejected the request (HTTP 429).", True, False),
        (httpx.Response(502, text="<html>"), "LinkedIn failed (HTTP 502).", True, True),
        (LOST, "LinkedIn did not answer in time.", True, True),
        (UNREACHED, "LinkedIn could not be reached.", True, False),
    ],
)
async def test_a_failure_is_told_in_a_sentence(account, fake, answer, message, temporary, unclear):
    prepared = await account.prepare(Content("Hello", (Image("https://files.example/p/1.png"),)))
    fake.answer("post", answer)
    with pytest.raises(LinkedInError) as failure:
        await account.publish(prepared)
    error = failure.value
    assert (error.message, error.temporary, error.unclear) == (message, temporary, unclear)
    assert fake.kinds.count("post") == 1


async def test_a_comment_waits_until_linkedin_knows_the_post(account, fake):
    fake.answer("comment", NOT_KNOWN_YET, NOT_KNOWN_YET)
    await account.comment(POST, "Read more (now) #here")
    assert fake.slept == [5.0, 15.0]
    # A comment is plain text, unlike the text of a post.
    comment = {"actor": MEMBER, "object": POST, "message": {"text": "Read more (now) #here"}}
    assert fake.calls[-1].body == comment


async def test_a_comment_goes_to_the_address_without_a_version(account, fake):
    await account.comment(POST, "Read more")
    (call,) = fake.calls
    assert call.path == "api.linkedin.com/v2/socialActions/urn%3Ali%3Ashare%3A1/comments"
    assert "linkedin-version" not in call.request.headers
    assert call.request.headers["x-restli-protocol-version"] == "2.0.0"
    assert call.request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("answers", "sent"),
    [
        ([LOST], 1),
        ([refusal(500, "Unable to obtain activity")], 1),
        ([refusal(403)], 1),
        ([NOT_KNOWN_YET, LOST], 2),
        ([NOT_KNOWN_YET] * 5, 4),
    ],
)
async def test_a_comment_that_may_be_there_is_not_sent_again(account, fake, answers, sent):
    fake.answer("comment", *answers)
    with pytest.raises(LinkedInError):
        await account.comment(POST, "Read more")
    assert fake.kinds.count("comment") == sent


@pytest.fixture
def ready(with_apps, no_delays, fake_assets, platforms):
    platforms.storage.files[VIDEO.url] = DATA
    agree(with_apps, "linkedin")
    return with_apps


def film_of(**changes):
    return post_of(channels=["linkedin"], media=(VIDEO,), **changes)


def target_of(config):
    with stored(config) as store:
        return store.post("acme", "po_1").target("linkedin")


async def test_a_video_goes_out_with_its_comment(ready, clock, fake, caplog):
    caplog.set_level(logging.DEBUG)
    store_post(ready, film_of(cover=COVER, first_comment="Read more"))
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert (target.status, target.published_id) == ("published", POST)
    assert target.permalink == f"https://www.linkedin.com/feed/update/{POST}/"
    # The cover went out with the video.
    assert (target.cover_status, target.comment_status) == (None, "published")
    assert (fake.kinds.count("post"), fake.kinds[-1]) == (1, "comment")
    assert "Published tenant=acme channel=linkedin post=po_1" in caplog.messages
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith(("app", "http"))
    )
    for secret in ("access-token-of", "secret-of-the-app", "https://", "First line", "Read more"):
        assert secret not in logged


async def test_a_pdf_goes_out(ready, clock, fake):
    pdf = Medium("https://files.example/o/acme/1/document_4x5_1.pdf", KEPT, UNTIL)
    store_post(ready, post_of(channels=["linkedin"], media=(pdf,)))
    async with running(ready, clock) as client:
        await settled(client)
    assert target_of(ready).status == "published"
    media = {"id": "urn:li:document:1", "title": "First line of the caption"}
    assert fake.bodies("post")[0]["content"] == {"media": media}


@pytest.mark.parametrize(
    ("answer", "status"),
    [(LOST, "unknown"), (refusal(500), "unknown"), (refusal(422, "Duplicate post"), "failed")],
)
async def test_the_request_that_publishes_is_never_repeated(ready, clock, fake, answer, status):
    fake.answer("post", answer)
    store_post(ready, film_of(first_comment="Read more"))
    for _ in range(2):
        async with running(ready, clock) as client:
            await settled(client)
    target = target_of(ready)
    assert (target.status, target.comment_status) == (status, None)
    assert target.error.endswith(MAYBE_OUT) is (status == "unknown")
    assert (fake.kinds.count("post"), "comment" in fake.kinds) == (1, False)


async def test_after_a_crash_there_is_nothing_to_ask_for(ready, clock, fake):
    sent = {"status": "publishing", "committed_at": NOW - 60}
    store_post(ready, film_of(publish_at=NOW - 60), linkedin=sent)
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert (target.status, fake.calls) == ("unknown", [])
    assert target.error == f"The service stopped while it published. {MAYBE_OUT}"


async def test_a_comment_whose_answer_was_lost_stays_open(ready, clock, fake):
    fake.answer("comment", LOST)
    store_post(ready, film_of(first_comment="Read more"))
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert (target.status, target.comment_status) == ("published", "unknown")
    assert target.comment_error == f"LinkedIn did not answer in time. {MAYBE_THERE}"


@pytest.mark.parametrize(
    ("left", "status"), [(HOUR // 2, "published"), (0, "failed"), (-DAY, "failed")]
)
async def test_without_a_refresh_token_the_consent_just_ends(ready, clock, fake, left, status):
    agree(ready, "linkedin", access_until=NOW + left)
    store_post(ready, film_of())
    async with running(ready, clock) as client:
        await settled(client)
    target = target_of(ready)
    assert target.status == status
    if status == "failed":
        expected = "The consent of the account at LinkedIn has run out. Connect it again."
        assert (target.error, fake.calls) == (expected, [])


async def test_linkedin_tells_no_numbers(ready, clock, fake):
    out = {"status": "published", "published_id": POST, "published_at": NOW}
    store_post(ready, film_of(), linkedin=out)
    async with running(ready, clock) as client:
        answer = await client.get("/v1/posts/po_1/insights", headers=bearer("acme-key"))
    (numbers,) = answer.json()["insights"]["targets"]
    assert numbers["error"] == "LinkedIn tells no numbers of the posts on a profile."
    assert (numbers["views"], fake.calls) == (None, [])

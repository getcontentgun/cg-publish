import logging

import httpx
import pytest

from app import meta
from app.meta import (
    Content,
    Facebook,
    Graph,
    GraphError,
    Image,
    Instagram,
    Page,
    as_page,
    read_page,
)
from tests.fake_graph import INSTAGRAM_ID, PAGE_ID, PAGE_TOKEN, TOKEN, failure

TEXT = "First line\n\nThe rest of the caption"
IMAGES = [f"https://files.example/p/acme/{number}/card.png" for number in range(1, 7)]

LOST = httpx.ReadTimeout("no answer")
BROKEN = httpx.RemoteProtocolError("Server disconnected")
UNREACHED = httpx.ConnectError("no route")


@pytest.fixture
async def graph(fake):
    async with meta.new_client() as client:
        yield Graph(client, version="v27.0", token=TOKEN, sleep=fake.sleep)


def content_of(urls=IMAGES, **fields):
    return Content(TEXT, tuple(Image(url) for url in urls), **fields)


def channel_of(name, graph):
    return Instagram(graph, INSTAGRAM_ID) if name == "instagram" else Facebook(graph, PAGE_ID)


async def test_the_page_names_its_instagram_account(graph, fake):
    assert await read_page(graph, PAGE_ID) == Page(PAGE_ID, "Acme GmbH", INSTAGRAM_ID, "acme")
    assert fake.calls[0].path == PAGE_ID
    fields = fake.calls[0].request.url.params["fields"]
    assert fields == "name,instagram_business_account{id,username}"


async def test_a_page_can_be_without_an_instagram_account(graph, fake):
    fake.page = {"name": "Acme GmbH", "id": PAGE_ID}
    assert await read_page(graph, PAGE_ID) == Page(PAGE_ID, "Acme GmbH", None, None)


async def test_as_the_page_every_request_has_the_token_of_the_page(graph, fake):
    facebook = Facebook(await as_page(graph, PAGE_ID), PAGE_ID)
    published = await facebook.publish(await facebook.prepare(content_of(IMAGES[:2])))
    await facebook.permalink(published)
    asked, *others = [call.request.headers["authorization"] for call in fake.calls]
    assert fake.kinds == ["access_token", "photos", "photos", "feed", "permalink_url"]
    assert asked == f"Bearer {TOKEN}"
    assert set(others) == {f"Bearer {PAGE_TOKEN}"}


async def test_without_a_token_of_the_page_the_reason_is_told(graph, fake):
    fake.page_token = None
    with pytest.raises(GraphError, match="The system user needs the right to create content"):
        await as_page(graph, PAGE_ID)


async def test_an_instagram_image_is_prepared_and_then_published(graph, fake):
    instagram = Instagram(graph, INSTAGRAM_ID)
    prepared = await instagram.prepare(content_of(IMAGES[:1]))
    assert fake.kinds == ["media", "status_code"]
    assert fake.calls[0].path == f"{INSTAGRAM_ID}/media"
    assert fake.calls[0].body == {"image_url": IMAGES[0], "caption": TEXT}
    assert prepared.container_id == "container-1"

    assert await instagram.publish(prepared) == "media-2"
    assert fake.calls[-1].path == f"{INSTAGRAM_ID}/media_publish"
    assert fake.calls[-1].body == {"creation_id": "container-1"}


async def test_an_instagram_carousel_keeps_the_order_of_its_slides(graph, fake):
    fake.statuses["container-1"] = ["IN_PROGRESS", "IN_PROGRESS", "IN_PROGRESS", "FINISHED"]
    prepared = await Instagram(graph, INSTAGRAM_ID).prepare(content_of())

    *slides, carousel = fake.bodies("media")
    assert all(slide["is_carousel_item"] is True and "caption" not in slide for slide in slides)
    assert (carousel["media_type"], carousel["caption"]) == ("CAROUSEL", TEXT)
    assert [fake.images[child] for child in carousel["children"].split(",")] == IMAGES
    assert prepared.body == {"creation_id": prepared.container_id}
    assert prepared.container_id not in carousel["children"].split(",")
    assert "media_publish" not in fake.kinds


async def test_a_facebook_image_is_one_request(graph, fake):
    facebook = Facebook(graph, PAGE_ID)
    prepared = await facebook.prepare(content_of(IMAGES[:1]))
    assert fake.calls == []

    assert await facebook.publish(prepared) == f"{PAGE_ID}_photo-1"
    assert fake.kinds == ["photos"]
    assert fake.calls[0].path == f"{PAGE_ID}/photos"
    assert fake.calls[0].body == {"url": IMAGES[0], "caption": TEXT, "published": True}


async def test_a_facebook_carousel_uploads_its_photos_unpublished_first(graph, fake):
    facebook = Facebook(graph, PAGE_ID)
    prepared = await facebook.prepare(content_of())
    assert fake.kinds == ["photos"] * len(IMAGES)
    assert all(body["published"] is False for body in fake.bodies("photos"))

    published = await facebook.publish(prepared)
    assert published.startswith(f"{PAGE_ID}_")
    assert fake.calls[-1].path == f"{PAGE_ID}/feed"
    body = fake.calls[-1].body
    assert body["message"] == TEXT
    assert [fake.images[photo["media_fbid"]] for photo in body["attached_media"]] == IMAGES


@pytest.mark.parametrize("count", [1, 2])
async def test_instagram_takes_every_field_before_it_publishes(graph, fake, count):
    images = (Image(IMAGES[0], "One"), Image(IMAGES[1], "Two"))[:count]
    fields = {"ai_generated": True, "collaborators": ("partner", "guest"), "place_id": "42"}
    await Instagram(graph, INSTAGRAM_ID).prepare(Content(TEXT, images, **fields))
    details = {
        "caption": TEXT,
        "is_ai_generated": True,
        "collaborators": ["partner", "guest"],
        "location_id": "42",
    }
    pictures = [{"image_url": image.url, "alt_text": image.alt_text} for image in images]
    *slides, container = fake.bodies("media")
    if count == 1:
        assert (slides, container) == ([], pictures[0] | details)
    else:
        assert slides == [picture | {"is_carousel_item": True} for picture in pictures]
        children = "container-1,container-2"
        assert container == {"media_type": "CAROUSEL", "children": children} | details


@pytest.mark.parametrize("count", [1, 2])
async def test_facebook_gets_the_fields_it_has(graph, fake, count):
    images = (Image(IMAGES[0], "Alt text"), Image(IMAGES[1]))[:count]
    fields = {"ai_generated": True, "collaborators": ("partner",), "place_id": "42"}
    facebook = Facebook(graph, PAGE_ID)
    await facebook.publish(await facebook.prepare(Content(TEXT, images, **fields)))
    photo, *others = fake.bodies("photos")
    described = {"url": IMAGES[0], "alt_text_custom": "Alt text"}
    if count == 1:
        assert photo == described | {"caption": TEXT, "published": True, "place": "42"}
        assert others == fake.bodies("feed") == []
    else:
        assert photo == described | {"published": False}
        assert others == [{"url": IMAGES[1], "published": False}]
        attached = [{"media_fbid": "photo-1"}, {"media_fbid": "photo-2"}]
        assert fake.bodies("feed") == [{"message": TEXT, "attached_media": attached, "place": "42"}]


async def test_facebook_gets_the_ai_label_as_a_change_that_is_repeated(graph, fake):
    fake.answer("edit", failure(500, 2), LOST)
    await Facebook(graph, PAGE_ID).label("page_post")
    assert [(call.kind, call.path) for call in fake.calls] == [("edit", "page_post")] * 3
    assert fake.calls[-1].body == {"is_ai_generated": True}


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(200, json={"success": False}), "Meta did not make the change."),
        (failure(400, 100, "This content cannot be edited"), "This content cannot be edited."),
    ],
)
async def test_a_label_that_was_not_taken_is_no_success(graph, fake, answer, message):
    fake.answer("edit", answer)
    with pytest.raises(GraphError) as caught:
        await Facebook(graph, PAGE_ID).label("page_post")
    assert caught.value.message.endswith(message)
    assert fake.kinds == ["edit"]


@pytest.mark.parametrize("name", ["instagram", "facebook"])
@pytest.mark.parametrize("answer", [LOST, UNREACHED, failure(500, 2), failure(400, 100)])
async def test_a_comment_is_sent_once(graph, fake, name, answer):
    channel = channel_of(name, graph)
    await channel.comment("post-1", "Read more")
    fake.answer("comments", answer)
    with pytest.raises(GraphError):
        await channel.comment("post-2", "Read more")
    assert [call.path for call in fake.calls] == ["post-1/comments", "post-2/comments"]
    assert fake.bodies("comments") == [{"message": "Read more"}] * 2


async def test_a_carousel_sends_at_most_four_slides_at_a_time(graph, fake):
    await Facebook(graph, PAGE_ID).prepare(content_of(IMAGES * 3))
    assert fake.most_at_once == 4


@pytest.mark.parametrize("name", ["instagram", "facebook"])
async def test_the_token_is_in_the_header_and_nowhere_else(graph, fake, caplog, name):
    caplog.set_level(logging.DEBUG)
    channel = channel_of(name, graph)
    await read_page(graph, PAGE_ID)
    fake.answer("media" if name == "instagram" else "photos", LOST)
    published = await channel.publish(await channel.prepare(content_of()))
    await channel.permalink(published)
    for call in fake.calls:
        assert call.request.headers["authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in str(call.request.url)
        assert TOKEN.encode() not in call.request.content
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith(("app", "httpx"))
    )
    assert "Asking Meta again" in logged
    assert not any(secret in logged for secret in (TOKEN, "https://", TEXT[:10]))


async def test_a_container_is_asked_for_until_it_is_finished(graph, fake):
    fake.statuses["container-1"] = ["IN_PROGRESS", "IN_PROGRESS", "FINISHED"]
    await Instagram(graph, INSTAGRAM_ID).prepare(content_of(IMAGES[:1]))
    assert fake.kinds == ["media", "status_code", "status_code", "status_code"]
    assert fake.slept == [1, 2]


async def test_a_container_that_never_finishes_is_given_up_after_five_minutes(graph, fake):
    fake.statuses["container-1"] = ["IN_PROGRESS"]
    with pytest.raises(GraphError, match="still processing the media after 5 minutes"):
        await Instagram(graph, INSTAGRAM_ID).prepare(content_of(IMAGES[:1]))
    assert sum(fake.slept) == 300


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (
            "ERROR Media upload has failed with error code 2207026",
            "(status ERROR): Media upload has failed with error code 2207026.",
        ),
        ("ERROR Nothing at https://files.example/p/x.png", "Nothing at [redacted]."),
        ("EXPIRED", "Instagram could not process the media (status EXPIRED)."),
    ],
)
async def test_a_container_that_fails_tells_why(graph, fake, status, message):
    fake.statuses["container-1"] = [status]
    with pytest.raises(GraphError) as caught:
        await Instagram(graph, INSTAGRAM_ID).prepare(content_of(IMAGES[:1]))
    assert caught.value.message.endswith(message)
    assert fake.slept == []


async def test_what_is_invisible_is_repeated_when_meta_fails(graph, fake):
    fake.answer("media", failure(500, 2), LOST, UNREACHED)
    fake.answer("status_code", failure(503, None))
    await Instagram(graph, INSTAGRAM_ID).prepare(content_of(IMAGES[:1]))
    assert fake.kinds == ["media"] * 4 + ["status_code"] * 2
    assert fake.slept == [2, 10, 30, 2]


async def test_what_keeps_failing_is_given_up(graph, fake):
    fake.answer("photos", *[failure(500, 1)] * 10)
    with pytest.raises(GraphError, match="Slide 1: Meta failed"):
        await Facebook(graph, PAGE_ID).prepare(content_of(IMAGES[:2]))
    assert max(fake.slept) == 30


async def test_a_refusal_is_not_repeated(graph, fake):
    fake.answer("media", failure(400, 9004, error_subcode=2207052))
    with pytest.raises(GraphError):
        await Instagram(graph, INSTAGRAM_ID).prepare(content_of(IMAGES[:1]))
    assert (fake.kinds, fake.slept) == (["media"], [])


async def test_a_slide_that_fails_is_named_and_stops_the_others(graph, fake):
    fake.answer("photos", httpx.Response(200, json={"id": "photo-a"}), failure(message="No image"))
    with pytest.raises(GraphError) as caught:
        await Facebook(graph, PAGE_ID).prepare(content_of(IMAGES * 3))
    expected = "Slide 2: Meta rejected the request (HTTP 400, code 100): No image."
    assert caught.value.message == expected
    assert len(fake.calls) < 18


@pytest.mark.parametrize("name", ["instagram", "facebook"])
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize(
    "answer",
    [
        LOST,
        BROKEN,
        UNREACHED,
        failure(500, 2),
        failure(400, -1, error_subcode=2207001),
        failure(400, 9007, error_subcode=2207027),
        failure(400, 4, is_transient=True),
        httpx.Response(200, text="no JSON"),
    ],
    ids=lambda answer: type(answer).__name__,
)
async def test_the_request_that_publishes_is_never_sent_twice(graph, fake, name, count, answer):
    channel = channel_of(name, graph)
    prepared = await channel.prepare(content_of(IMAGES[:count]))
    fake.calls.clear()
    kind = prepared.path.rpartition("/")[2]
    fake.answer(kind, answer)
    with pytest.raises(GraphError):
        await channel.publish(prepared)
    assert fake.kinds.count(kind) == 1
    assert set(fake.kinds) <= {kind, "status_code"}


async def test_instagram_counts_as_published_when_the_container_says_so(graph, fake):
    instagram = Instagram(graph, INSTAGRAM_ID)
    prepared = await instagram.prepare(content_of(IMAGES[:1]))
    fake.answer("media_publish", LOST)
    fake.answer("status_code", failure(500, 2))
    fake.statuses["container-1"] = ["FINISHED", "PUBLISHED"]
    fake.slept.clear()
    assert await instagram.publish(prepared) is None
    assert fake.slept == [0, 5, 10]


async def test_after_a_clear_refusal_the_container_is_asked_once(graph, fake):
    instagram = Instagram(graph, INSTAGRAM_ID)
    prepared = await instagram.prepare(content_of(IMAGES[:1]))
    fake.calls.clear()
    fake.answer("media_publish", failure(400, 9007, "The media is not ready"))
    with pytest.raises(GraphError, match="The media is not ready"):
        await instagram.publish(prepared)
    assert fake.kinds == ["media_publish", "status_code"]


@pytest.mark.parametrize(
    ("answer", "message", "temporary", "unclear"),
    [
        (
            failure(
                400,
                9004,
                "Only photo or video can be accepted as media type.",
                error_subcode=2207052,
                error_user_msg="The media could not be fetched from this URI",
            ),
            "Meta rejected the request (HTTP 400, code 9004, subcode 2207052): "
            "The media could not be fetched from this URI.",
            False,
            False,
        ),
        (
            failure(400, 190, "Error validating access token:\n the session expired."),
            "Meta rejected the request (HTTP 400, code 190): "
            "Error validating access token: the session expired.",
            False,
            False,
        ),
        (
            failure(400, 4, "Application request limit reached", is_transient=True),
            "Meta rejected the request (HTTP 400, code 4): Application request limit reached.",
            True,
            False,
        ),
        (
            failure(400, -2, "Timeout downloading media", error_subcode=2207003),
            "Meta rejected the request (HTTP 400, code -2, subcode 2207003): "
            "Timeout downloading media.",
            True,
            False,
        ),
        (
            failure(400, -1, "Instagram server error. Try again.", error_subcode=2207001),
            "Meta failed (HTTP 400, code -1, subcode 2207001): Instagram server error. Try again.",
            True,
            True,
        ),
        (httpx.Response(502, text="<html>"), "Meta failed (HTTP 502).", True, True),
        (httpx.Response(200, json=[]), "Meta failed (HTTP 200).", True, True),
        (LOST, "Meta did not answer in time.", True, True),
        (BROKEN, "The connection to Meta broke off.", True, True),
        (UNREACHED, "Meta could not be reached.", True, False),
    ],
)
async def test_an_error_is_a_sentence_that_says_what_meta_said(
    graph, fake, answer, message, temporary, unclear
):
    fake.answer("feed", answer)
    with pytest.raises(GraphError) as caught:
        await graph.publish(f"{PAGE_ID}/feed", {})
    error = caught.value
    assert (error.message, error.temporary, error.unclear) == (message, temporary, unclear)
    # A chained error of httpx would bring the request into the traceback.
    assert error.__context__ is None or error.__suppress_context__


async def test_an_error_quotes_neither_the_token_nor_a_url(graph, fake):
    said = f"Malformed access token {TOKEN}, see https://files.example/p/acme/x.png for"
    fake.answer("name", failure(400, 190, f"{said} {'more ' * 200}"))
    with pytest.raises(GraphError) as caught:
        await read_page(graph, PAGE_ID)
    message = caught.value.message
    assert "Malformed access token [redacted], see [redacted] for more" in message
    assert TOKEN not in message and "https://" not in message
    assert len(message) < 500


@pytest.mark.parametrize("name", ["instagram", "facebook"])
async def test_a_published_post_has_its_address(graph, name):
    address = {
        "instagram": "https://www.instagram.com/p/post-1/",
        "facebook": "https://www.facebook.com/post-1",
    }
    assert await channel_of(name, graph).permalink("post-1") == address[name]


@pytest.mark.parametrize(
    ("name", "kind"), [("instagram", "permalink"), ("facebook", "permalink_url")]
)
async def test_an_address_that_cannot_be_read_is_no_failure(graph, fake, caplog, name, kind):
    caplog.set_level(logging.INFO)
    fake.answer(kind, failure(400, 100))
    assert await channel_of(name, graph).permalink("post-1") is None
    assert [record.levelname for record in caplog.records] == ["INFO"]

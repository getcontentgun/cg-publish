import re

import httpx
import pytest

from scripts import try_meta
from tests.fake_graph import PAGE_ID, PAGE_TOKEN, TOKEN, failure

IMAGES = [f"https://files.example/o/acme/{number}/card.png" for number in (1, 2)]
ALL_FIELDS = ("--place", "42", "--collaborator", "partner", "--collaborator", "guest")

pytestmark = pytest.mark.usefixtures("no_delays")


async def run(*options):
    return await try_meta.main(try_meta.parse([PAGE_ID, *IMAGES, *options]), TOKEN)


def states(output):
    return [line.split()[0] for line in output.splitlines() if line.startswith(("ok", "FAILED"))]


def names(output):
    return re.findall(r"^(?:ok|FAILED) +(.+) \(\d+ s\):", output, re.MULTILINE)


def paths(fake, kind):
    return [call.path for call in fake.calls if call.kind == kind]


def headers(fake, kind):
    return [call.request.headers["authorization"] for call in fake.calls if call.kind == kind]


async def test_nothing_becomes_visible_by_default(fake, capsys):
    assert await run(*ALL_FIELDS) == 0
    assert "media_publish" not in fake.kinds
    made = fake.bodies("photos") + fake.bodies("feed")
    assert len(made) == 6 and all(body["published"] is False for body in made)
    deleted = paths(fake, "delete")
    assert len(deleted) == len(set(deleted)) == 6
    # The label and the comment are on the hidden carousel, which is gone again.
    (labelled,), (commented,) = paths(fake, "edit"), paths(fake, "comments")
    assert commented == f"{labelled}/comments" and labelled in deleted

    output = capsys.readouterr().out
    assert set(states(output)) == {"ok"}
    assert TOKEN not in output and PAGE_TOKEN not in output


@pytest.mark.parametrize("options", [(), ALL_FIELDS])
async def test_every_field_is_tried_on_its_own_before_all_together(fake, capsys, options):
    assert await run(*options) == 0
    instagram = ["alt text", "place", "AI label", "collaborators", "11 slides", "image", "carousel"]
    facebook = ["alt text", "place", "image", "carousel"]
    skipped = () if options else ("place", "collaborators")
    assert names(capsys.readouterr().out) == [
        *(f"Instagram, {name}" for name in instagram if name not in skipped),
        *(f"Facebook, {name}" for name in facebook if name not in skipped),
    ]
    fields = {"alt_text", "is_ai_generated", "location_id", "collaborators"}
    tried = [fields & body.keys() for body in fake.bodies("media") if "caption" in body]
    given = fields if options else {"alt_text", "is_ai_generated"}
    alone = [{field} for field in ("alt_text", "location_id", "is_ai_generated", "collaborators")]
    assert tried[:-3] == [field for field in alone if field <= given]
    assert tried[-3:] == [set(), given, given - {"alt_text"}]


async def test_the_carousel_of_eleven_slides_is_tried_but_never_published(fake):
    assert await run("--publish") == 0
    carousels = [body for body in fake.bodies("media") if "children" in body]
    assert [len(body["children"].split(",")) for body in carousels] == [11, 2]
    assert len(fake.bodies("media_publish")) == 2


async def test_publish_puts_an_image_and_a_carousel_on_both_channels(fake, capsys):
    assert await run("--publish", "--text", "Hello", "--comment", "Read more") == 0
    assert [body["published"] for body in fake.bodies("photos")] == [False, True, False, False]
    assert [body["message"] for body in fake.bodies("feed")] == ["Hello"]
    assert fake.bodies("comments") == [{"message": "Read more"}] * 4
    assert len(fake.bodies("edit")) == 2
    output = capsys.readouterr().out
    # Only the hidden photo with the alt text is deleted.
    (deleted,) = paths(fake, "delete")
    assert deleted not in output
    assert output.count("https://www.instagram.com/p/") == 2
    assert output.count("https://www.facebook.com/") == 2


async def test_facebook_gets_the_token_of_the_page_and_instagram_the_given_one(fake):
    assert await run() == 0
    assert set(headers(fake, "photos") + headers(fake, "feed")) == {f"Bearer {PAGE_TOKEN}"}
    assert set(headers(fake, "media")) == {f"Bearer {TOKEN}"}


async def test_what_cannot_be_deleted_again_is_named_with_the_reason(fake, capsys):
    done = httpx.Response(200, json={"success": True})
    fake.answer("delete", done, done, failure(400, 100, "Unsupported delete request"))
    assert await run() == 0
    output = capsys.readouterr().out
    reason = "Meta rejected the request (HTTP 400, code 100): Unsupported delete request."
    assert f"was not deleted: {reason}" in output
    assert output.count("made unpublished and deleted again") == 2


@pytest.mark.parametrize(("read_again", "gone"), [(False, True), (True, False)])
async def test_photos_that_went_along_with_their_post_count_as_deleted(
    fake, capsys, read_again, gone
):
    done, there = (httpx.Response(200, json=body) for body in ({"success": True}, {"id": "1"}))
    missing = failure(400, 100, "Object does not exist", error_subcode=33)
    fake.answer("delete", done, done, done, missing, missing)
    fake.answer("id", there, there, *([there] if read_again else [missing]) * 2)
    assert await run() == 0
    output = capsys.readouterr().out
    assert ("was not deleted" not in output) == gone
    assert output.count("made unpublished and deleted again") == (3 if gone else 2)


async def test_a_refused_label_hides_neither_the_comment_nor_the_post(fake, capsys):
    refused = failure(400, 100, "This content cannot be edited")
    reason = "AI label: Meta rejected the request (HTTP 400, code 100): This content cannot be"
    fake.answer("edit", refused)
    assert await run() == 1
    output = capsys.readouterr().out
    assert states(output) == ["ok"] * 7 + ["FAILED"]
    assert "made unpublished and deleted again\n" in output
    assert reason in output and "comment: added" in output

    fake.answer("edit", refused)
    assert await run("--publish") == 1
    output = capsys.readouterr().out
    assert states(output) == ["ok"] * 6 + ["FAILED", "ok"]
    assert output.count("published as ") == 4 and reason in output


async def test_what_the_token_may_do_is_shown(fake, capsys):
    fake.granted.append(("pages_show_list", "declined"))
    fake.tasks["42"] = ["MANAGE"]
    assert await run() == 0
    output = capsys.readouterr().out
    assert "Permissions of the token: instagram_basic, pages_manage_posts\n" in output
    assert "Tasks on the page: CREATE_CONTENT, MODERATE\n" in output

    del fake.tasks[PAGE_ID]
    fake.answer("permission", failure(400, 100, "Unsupported get request"))
    assert await run() == 0
    output = capsys.readouterr().out
    assert "Permissions of the token: unknown, Meta rejected the" in output
    assert "Tasks on the page: none\n" in output


async def test_an_unclear_outcome_is_not_tried_again(fake, capsys):
    hidden = httpx.Response(200, json={"id": "photo-a"})
    fake.answer("photos", hidden, httpx.ReadTimeout("no answer"))
    assert await run("--publish") == 1
    assert [body["published"] for body in fake.bodies("photos")] == [False, True, False, False]
    assert "look before another run" in capsys.readouterr().out


async def test_a_refused_flow_does_not_stop_the_others(fake, capsys):
    fake.answer("media", failure(400, 9004, "The image format is not supported"))
    assert await run() == 1
    assert states(capsys.readouterr().out) == ["FAILED"] + ["ok"] * 7


@pytest.mark.parametrize(
    "argv",
    [
        ["acme", *IMAGES],
        [PAGE_ID, IMAGES[0]],
        [PAGE_ID, "http://127.0.0.1/a.png", "b.png"],
        [PAGE_ID, *IMAGES, "--place", "Berlin"],
    ],
)
def test_wrong_arguments_are_refused(argv, capsys):
    with pytest.raises(SystemExit):
        try_meta.parse(argv)

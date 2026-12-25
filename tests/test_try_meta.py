import re

import httpx
import pytest

from app import meta
from scripts import try_meta
from tests.fake_graph import PAGE_ID, PAGE_TOKEN, TOKEN, failure

IMAGES = [f"https://files.example/o/acme/{number}/card.png" for number in (1, 2)]
FILMS = [f"https://files.example/films/{number}.mp4" for number in (1, 2)]
ALL_FIELDS = ("--place", "42", "--collaborator", "partner", "--collaborator", "guest")
REEL = ("--video", FILMS[0], "--cover", IMAGES[0])

pytestmark = pytest.mark.usefixtures("no_delays")


async def run(*options, images=IMAGES):
    return await try_meta.main(try_meta.parse([PAGE_ID, *images, *options]), TOKEN)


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
    instagram, facebook = ["numbers", *instagram], ["numbers", "alt text", "place"]
    facebook += ["image", "carousel"]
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
    published = [line for line in output.splitlines() if "published as " in line]
    assert ["https://www.instagram.com/p/" in line for line in published] == [True] * 2 + [
        False
    ] * 2
    assert ["https://www.facebook.com/" in line for line in published] == [False] * 2 + [True] * 2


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
    assert states(output) == ["ok"] * 9 + ["FAILED"]
    assert "made unpublished and deleted again\n" in output
    assert reason in output and "comment: added" in output

    fake.answer("edit", refused)
    assert await run("--publish") == 1
    output = capsys.readouterr().out
    assert states(output) == ["ok"] * 8 + ["FAILED", "ok"]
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
    assert states(capsys.readouterr().out) == ["ok", "FAILED"] + ["ok"] * 8


async def test_with_the_page_alone_it_only_reads(fake, capsys):
    assert await run(images=[]) == 0
    assert {call.request.method for call in fake.calls} == {"GET"}
    output = capsys.readouterr().out
    assert names(output) == ["Instagram, numbers", "Facebook, numbers"]
    numbers = "views 1520, reach 1103, likes 48, comments 5, shares 9, saves 12"
    assert output.count(numbers) == 3
    kinds = [("CAROUSEL_ALBUM", "media-a"), ("IMAGE", "media-b"), ("VIDEO", "media-d")]
    assert all(f"{kind}: {numbers}" in output for kind, _ in kinds)
    post, reel = f"{PAGE_ID}_a", f"{PAGE_ID}_post-of-video-a"
    asked = [path.removesuffix("/insights") for path in paths(fake, "insights")]
    assert asked == [*(media for _, media in kinds), post, reel]
    numbers = "views 310, reach 280, likes 14, comments 0, shares 1, saves -"
    assert f"post {post}: {numbers}" in output and f"reel video-a: {numbers}" in output
    assert f"reel video-a: out as {reel}, https://www.facebook.com/{reel}" in output


async def test_an_account_without_posts_has_no_numbers(fake, capsys):
    fake.out = dict.fromkeys(fake.out, [])
    assert await run(images=[]) == 0
    assert capsys.readouterr().out.count("s): no post yet\n") == 2


async def test_a_reel_that_does_not_say_that_it_is_out_ends_the_wait(fake, capsys, monkeypatch):
    monkeypatch.setattr(try_meta, "OUT_S", 0.05)
    monkeypatch.setattr(meta, "VIDEO_POLL_DELAYS_S", (60.0,))
    fake.videos["video-a"] = ["processing"]
    assert await run(images=[]) == 1
    assert "FAILED  Facebook, numbers" in (output := capsys.readouterr().out)
    assert "No end after 0.05 seconds." in output


async def test_a_reel_stays_hidden_and_is_deleted_again(fake, capsys):
    assert await run(*REEL, *ALL_FIELDS, images=[]) == 0
    output = capsys.readouterr().out
    assert names(output) == [
        "Instagram, numbers",
        "Instagram, reel 1",
        "Facebook, numbers",
        "Facebook, reel 1",
    ]
    assert "media_publish" not in fake.kinds
    (container,) = fake.bodies("media")
    assert (container["video_url"], container["cover_url"]) == (FILMS[0], IMAGES[0])
    assert {"caption", "location_id", "is_ai_generated", "collaborators"} <= container.keys()
    (finish,) = fake.bodies("finish")
    assert finish["video_state"] == "DRAFT"
    assert {"description", "place", "is_ai_generated"} <= finish.keys()
    (deleted,) = paths(fake, "delete")
    assert deleted == finish["video_id"]
    for line in ("draft: made", "processing: done", "cover: added", f"deletion of {deleted}: done"):
        assert f" {line}\n" in output
    # Before and after the draft.
    assert paths(fake, "thumbnails") == [f"{deleted}/thumbnails"] * 2
    assert fake.kinds.index("thumbnails") < fake.kinds.index("finish")
    assert TOKEN not in output and PAGE_TOKEN not in output


async def test_publish_puts_every_reel_on_both_channels(fake, capsys):
    fake.processed = ["processing", "published"]
    assert await run(*REEL, "--video", FILMS[1], "--publish", images=[]) == 0
    output = capsys.readouterr().out
    assert names(output)[1:] == [
        "Instagram, reel 1",
        "Instagram, reel 2",
        "Facebook, numbers",
        "Facebook, reel 1",
        "Facebook, reel 2",
    ]
    assert [body["video_state"] for body in fake.bodies("finish")] == ["PUBLISHED"] * 2
    assert (output.count("published as "), output.count("cover: added")) == (4, 2)
    assert (len(fake.bodies("comments")), fake.bodies("edit")) == (4, [])
    assert "delete" not in fake.kinds


async def test_what_a_draft_cannot_take_does_not_count(fake, capsys):
    refused = failure(400, 100, "Unsupported post request")
    fake.answer("thumbnails", refused)
    fake.answer("comments", refused)
    assert await run(*REEL, images=[]) == 0
    output = capsys.readouterr().out
    reason = "Meta rejected the request (HTTP 400, code 100): Unsupported post request."
    assert f"cover before the draft (does not count): {reason}" in output
    assert f"comment (does not count): {reason}" in output
    assert "cover: added" in output


async def test_a_draft_that_facebook_cannot_process_is_deleted_all_the_same(fake, capsys):
    fake.processed = ["broken The aspect ratio is not supported"]
    assert await run(*REEL, images=[]) == 1
    output = capsys.readouterr().out
    assert states(output) == ["ok", "ok", "ok", "FAILED"]
    reason = "Facebook could not process the video: The aspect ratio is not supported."
    assert f"processing: {reason}" in output
    assert len(paths(fake, "delete")) == 1


async def test_a_cover_that_instagram_refuses_is_told_apart_from_the_video(fake, capsys):
    fake.answer("media", failure(400, 9004, "The image format is not supported"))
    assert await run(*REEL, images=[]) == 1
    output = capsys.readouterr().out
    assert states(output) == ["ok", "FAILED", "ok", "ok"]
    assert "without the cover: the container is finished" in output
    assert ["cover_url" in body for body in fake.bodies("media")] == [True, False]


@pytest.mark.parametrize(
    "argv",
    [
        ["acme", *IMAGES],
        [PAGE_ID, IMAGES[0]],
        [PAGE_ID, "http://127.0.0.1/a.png", "b.png"],
        [PAGE_ID, "--video", "http://127.0.0.1/a.mp4"],
        [PAGE_ID, "--video", FILMS[0], "--cover", "a.png"],
        [PAGE_ID, *IMAGES, "--cover", IMAGES[0]],
        [PAGE_ID, "--publish"],
        [PAGE_ID, *IMAGES, "--place", "Berlin"],
    ],
)
def test_wrong_arguments_are_refused(argv, capsys):
    with pytest.raises(SystemExit):
        try_meta.parse(argv)


def test_the_options_can_stand_anywhere():
    arguments = try_meta.parse(["--video", FILMS[0], PAGE_ID, *IMAGES, "--video", FILMS[1]])
    assert (arguments.page_id, arguments.image_urls) == (PAGE_ID, IMAGES)
    assert arguments.videos == FILMS

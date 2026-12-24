import httpx
import pytest

from scripts import try_meta
from tests.fake_graph import PAGE_ID, PAGE_TOKEN, TOKEN, failure

IMAGES = [f"https://files.example/o/acme/{number}/card.png" for number in (1, 2)]

pytestmark = pytest.mark.usefixtures("no_delays")


async def run(*options):
    return await try_meta.main(try_meta.parse([PAGE_ID, *IMAGES, *options]), TOKEN)


def states(output):
    return [line.split()[0] for line in output.splitlines() if line.startswith(("ok", "FAILED"))]


def headers(fake, kind):
    return [call.request.headers["authorization"] for call in fake.calls if call.kind == kind]


async def test_nothing_becomes_visible_by_default(fake, capsys):
    assert await run() == 0
    assert "media_publish" not in fake.kinds
    made = fake.bodies("photos") + fake.bodies("feed")
    assert len(made) == 4 and all(body["published"] is False for body in made)
    deleted = [call.path for call in fake.calls if call.kind == "delete"]
    assert len(deleted) == len(set(deleted)) == 4

    output = capsys.readouterr().out
    assert states(output) == ["ok"] * 5
    assert TOKEN not in output and PAGE_TOKEN not in output


async def test_the_carousel_of_eleven_slides_is_tried_but_never_published(fake):
    assert await run("--publish") == 0
    carousels = [body for body in fake.bodies("media") if "children" in body]
    assert [len(body["children"].split(",")) for body in carousels] == [2, 11]
    assert len(fake.bodies("media_publish")) == 2


async def test_publish_puts_an_image_and_a_carousel_on_both_channels(fake, capsys):
    assert await run("--publish", "--text", "Hello") == 0
    assert [body["published"] for body in fake.bodies("photos")] == [True, False, False]
    assert [body["message"] for body in fake.bodies("feed")] == ["Hello"]
    assert "delete" not in fake.kinds
    output = capsys.readouterr().out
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
    assert output.count("made unpublished and deleted again") == 1


async def test_an_unclear_outcome_is_not_tried_again(fake, capsys):
    fake.answer("photos", httpx.ReadTimeout("no answer"))
    assert await run("--publish") == 1
    assert [body["published"] for body in fake.bodies("photos")] == [True, False, False]
    assert "look before another run" in capsys.readouterr().out


async def test_a_refused_flow_does_not_stop_the_others(fake, capsys):
    fake.answer("media", failure(400, 9004, "The image format is not supported"))
    assert await run() == 1
    assert states(capsys.readouterr().out) == ["FAILED", "ok", "ok", "ok", "ok"]


@pytest.mark.parametrize(
    "argv", [["acme", *IMAGES], [PAGE_ID, IMAGES[0]], [PAGE_ID, "http://127.0.0.1/a.png", "b.png"]]
)
def test_wrong_arguments_are_refused(argv, capsys):
    with pytest.raises(SystemExit):
        try_meta.parse(argv)

import asyncio
import logging

import httpx
import pytest

from app import insights
from tests.conftest import (
    NOW,
    VIDEO,
    bearer,
    connect,
    post_of,
    running,
    store_post,
    stored,
)
from tests.fake_graph import PAGE_TOKEN, TOKEN, failure

pytestmark = pytest.mark.usefixtures("no_delays", "fake_assets")

PATH = "/v1/posts/po_1/insights"
ACME = bearer("acme-key")
NONE = dict.fromkeys(("views", "reach", "likes", "comments", "shares", "saves"))
INSTAGRAM = {
    "channel": "instagram",
    "views": 1520,
    "reach": 1103,
    "likes": 48,
    "comments": 5,
    "shares": 9,
    "saves": 12,
    "error": None,
}
FACEBOOK = {
    "channel": "facebook",
    "views": 310,
    "reach": 280,
    "likes": 14,
    "comments": 0,
    "shares": 1,
    "saves": None,
    "error": None,
}


def out(published_id):
    return {"status": "published", "published_id": published_id, "published_at": NOW}


@pytest.fixture
def ready(config):
    connect(config, "acme")
    return config


async def numbers(config, clock):
    async with running(config, clock) as client:
        response = await client.get(PATH, headers=ACME)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["ok"], body["insights"]["id"]) == (True, "po_1")
    return body["insights"]["targets"]


async def test_every_channel_a_post_is_out_on_has_its_numbers(ready, clock, fake):
    store_post(ready, post_of(), instagram=out("media-1"), facebook=out("1_2"))
    assert await numbers(ready, clock) == [INSTAGRAM, FACEBOOK]
    asked = {call.path: call.body.get("metric") for call in fake.calls if call.kind == "insights"}
    assert asked == {
        "media-1/insights": "views,reach,likes,comments,shares,saved",
        "1_2/insights": "post_media_view,post_total_media_view_unique",
    }


async def test_a_channel_the_post_is_not_out_on_is_left_out(ready, clock, fake):
    failed = {"status": "failed", "error": "No."}
    store_post(ready, post_of(), instagram=failed, facebook=out("1_2"))
    assert await numbers(ready, clock) == [FACEBOOK]


async def test_a_planned_post_has_no_numbers_yet(ready, clock, fake):
    store_post(ready, post_of(publish_at=NOW + 60))
    assert await numbers(ready, clock) == []
    assert fake.calls == []


async def test_a_channel_that_fails_says_why_and_does_not_stop_the_other(
    ready, clock, fake, caplog
):
    caplog.set_level(logging.INFO)
    fake.answer("insights", failure(400, 10, f"No permission for {TOKEN} at https://a.example/b"))
    store_post(ready, post_of(), instagram=out("media-1"), facebook=out("1_2"))
    instagram, facebook = await numbers(ready, clock)
    message = (
        "Meta rejected the request (HTTP 400, code 10): No permission for [redacted] at [redacted]."
    )
    assert instagram == {"channel": "instagram", **NONE, "error": message}
    assert facebook == FACEBOOK
    logged = [record for record in caplog.records if record.name == "app.insights"]
    assert [(record.levelname, record.getMessage()) for record in logged] == [
        ("INFO", f"No numbers for tenant=acme channel=instagram post=po_1: {message}")
    ]
    assert not any(secret in caplog.text for secret in (TOKEN, PAGE_TOKEN))


async def test_a_post_whose_id_is_unknown_has_no_numbers(ready, clock, fake):
    store_post(ready, post_of(channels=["instagram"]), instagram=out(None))
    expected = "Meta did not tell the id of the post, so its numbers stay unknown."
    assert await numbers(ready, clock) == [{"channel": "instagram", **NONE, "error": expected}]
    assert fake.calls == []


async def test_without_the_connection_there_are_no_numbers(ready, clock, fake):
    store_post(ready, post_of(channels=["facebook"]), facebook=out("1_2"))
    with stored(ready) as store:
        store.disconnect("acme")
    expected = "Facebook is not connected for this tenant."
    assert await numbers(ready, clock) == [{"channel": "facebook", **NONE, "error": expected}]


async def test_the_numbers_do_not_take_longer_than_a_client_waits(ready, clock, fake, monkeypatch):
    monkeypatch.setattr(insights, "TIMEOUT_S", 0.05)
    fake.hold("reactions")
    store_post(ready, post_of(), instagram=out("media-1"), facebook=out("1_2"))
    expected = "Meta did not answer in time."
    assert await numbers(ready, clock) == [
        INSTAGRAM,
        {"channel": "facebook", **NONE, "error": expected},
    ]


async def test_the_numbers_of_a_reel_belong_to_its_post(ready, clock, fake):
    # Its post was not named when it went out.
    reel = post_of(channels=["facebook"], media=(VIDEO,))
    store_post(ready, reel, facebook=out("video-9") | {"container_id": "video-9"})
    assert await numbers(ready, clock) == [FACEBOOK]
    assert [call.path for call in fake.calls if call.kind == "insights"] == [
        "1234567890_post-of-video-9/insights"
    ]


async def test_the_channels_are_asked_at_the_same_time(ready, clock, fake):
    store_post(ready, post_of(), instagram=out("media-1"), facebook=out("1_2"))
    in_instagram, let_instagram = fake.hold("insights")
    in_facebook, let_facebook = fake.hold("access_token")
    async with running(ready, clock) as client:
        asking = asyncio.create_task(client.get(PATH, headers=ACME))
        async with asyncio.timeout(5):
            await asyncio.gather(in_instagram.wait(), in_facebook.wait())
        let_instagram.set()
        let_facebook.set()
        response = await asking
    assert response.json()["insights"]["targets"] == [INSTAGRAM, FACEBOOK]


async def test_an_unknown_post_has_no_numbers(ready, clock, fake):
    async with running(ready, clock) as client:
        response = await client.get("/v1/posts/po_9/insights", headers=ACME)
    assert (response.status_code, response.json()["error"]) == (404, "Unknown post.")


async def test_an_answer_that_is_no_json_is_a_failure_of_one_channel(ready, clock, fake):
    fake.answer("insights", httpx.Response(200, text="<html>"))
    store_post(ready, post_of(channels=["instagram"]), instagram=out("media-1"))
    (instagram,) = await numbers(ready, clock)
    assert instagram["error"] == "Meta failed (HTTP 200)."

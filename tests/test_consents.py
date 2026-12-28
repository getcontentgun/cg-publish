import logging

import httpx
import pytest

from app.store import Channel
from tests.conftest import (
    DAY,
    HOUR,
    NOW,
    VIDEO,
    agree,
    post_of,
    running,
    store_post,
    stored,
    ticks,
)
from tests.fake_youtube import CHANNEL_ID, refusal

pytestmark = pytest.mark.usefixtures("no_delays")

WEEK = 7 * DAY


@pytest.fixture
def fake(platforms):
    return platforms.youtube


@pytest.fixture
def ready(with_apps, fake):
    """A channel that was connected at NOW. Its access token lasts an hour, as they do at Google."""
    agree(with_apps, "youtube", access_until=NOW + 3599)
    return with_apps


def store_video(config, post_id, video_id, *, tenant="acme", **columns):
    out = {
        "status": "published",
        "container_id": video_id,
        "published_id": video_id,
        "permalink": f"https://www.youtube.com/watch?v={video_id}",
        "published_at": NOW,
    }
    post = post_of(post_id, tenant=tenant, channels=["youtube"], media=(VIDEO,))
    store_post(config, post, youtube=out | columns)


def ids_of(config, post_id, tenant="acme"):
    with stored(config) as store:
        target = store.post(tenant, post_id).target("youtube")
    return target.container_id, target.published_id, target.permalink


def grant_of(config, tenant="acme"):
    with stored(config) as store:
        return next(iter(store.grants(tenant)), None)


ADDRESS = "https://www.youtube.com/watch?v=video-1"
KNOWN = ("video-1", "video-1", ADDRESS)
FORGOTTEN = (None, None, None)


async def test_a_channel_is_asked_about_once_a_day(ready, clock, fake):
    await ticks(ready, clock, 0, DAY - 1)
    assert fake.calls == []
    fake.channels = [{"id": CHANNEL_ID, "snippet": {"title": "Acme Movies"}}]
    await ticks(ready, clock, DAY, DAY + HOUR)
    await ticks(ready, clock, 2 * DAY - 1)
    assert fake.kinds == ["refresh", "channels"]
    with stored(ready) as store:
        assert store.channels("acme") == [Channel("youtube", CHANNEL_ID, "Acme Movies")]
    await ticks(ready, clock, 2 * DAY)
    assert fake.kinds == ["refresh", "channels"] * 2


async def test_a_video_that_is_gone_is_forgotten(ready, clock, fake, caplog):
    caplog.set_level(logging.INFO)
    store_video(ready, "po_1", "video-1")
    store_video(ready, "po_2", "video-2")
    store_video(ready, "po_3", "video-3", status="unknown", published_id=None, permalink=None)
    fake.videos["video-1"] = b""
    await ticks(ready, clock, DAY)
    assert fake.bodies("video") == [{"part": "id", "id": "video-1,video-2,video-3"}]
    assert ids_of(ready, "po_1") == KNOWN
    assert ids_of(ready, "po_2") == ids_of(ready, "po_3") == FORGOTTEN
    with stored(ready) as store:
        known, gone = store.post("acme", "po_1"), store.post("acme", "po_2")
    assert (gone.target("youtube").status, gone.updated_at) == ("published", NOW + DAY)
    assert known.updated_at < NOW
    assert "Checked tenant=acme channel=youtube: 3 videos, 2 of them gone" in caplog.messages
    await ticks(ready, clock, 2 * DAY)
    assert fake.bodies("video")[1:] == [{"part": "id", "id": "video-1"}]


async def test_without_a_consent_a_channel_is_deleted_after_a_week(
    ready, clock, fake, reminders, caplog
):
    store_video(ready, "po_1", "video-1")
    fake.consent = False
    await ticks(ready, clock, DAY, DAY + 30, 2 * DAY, 5 * DAY)
    await ticks(ready, clock, DAY + WEEK - 1)
    ((tenant, channel, address, _),) = reminders.links
    assert (tenant, channel, address) == ("acme", "youtube", "team@acme.example")
    assert (grant_of(ready).ended_at, grant_of(ready).kept_until) == (NOW + DAY, NOW + DAY + WEEK)
    assert ids_of(ready, "po_1") == KNOWN

    asked = len(fake.calls)
    await ticks(ready, clock, DAY + WEEK, 30 * DAY)
    assert (grant_of(ready), ids_of(ready, "po_1")) == (None, FORGOTTEN)
    assert (len(fake.calls), len(reminders.links)) == (asked, 1)
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert warnings == [
        "Not connected tenant=acme channel=youtube: YouTube rejected the request (HTTP 400, "
        "invalid_grant): The consent is no longer valid. Connect the account again."
    ]


async def test_who_agrees_again_in_time_keeps_the_videos(ready, clock, fake, reminders):
    store_video(ready, "po_1", "video-1")
    fake.videos["video-1"] = b""
    fake.consent = False
    await ticks(ready, clock, DAY, DAY + 30)
    ((*_, link),) = reminders.links
    clock.now = NOW + DAY + HOUR
    async with running(ready, clock) as client:
        query = {"state": link.state, "code": "the-code"}
        assert (await client.get("/connect/youtube/", params=query)).status_code == 200
    await ticks(ready, clock, 2 * DAY + HOUR, DAY + WEEK)
    assert (grant_of(ready).ended_at, ids_of(ready, "po_1")) == (None, KNOWN)
    assert len(reminders.links) == 1


async def test_a_consent_that_counts_again_ends_nothing(ready, clock, fake, reminders):
    fake.consent = False
    await ticks(ready, clock, DAY, DAY + 30)
    fake.consent = True
    await ticks(ready, clock, 2 * DAY, DAY + WEEK)
    assert grant_of(ready).ended_at is None
    # The next end is told like the first one.
    fake.consent = False
    await ticks(ready, clock, 10 * DAY, 10 * DAY + 30)
    assert (grant_of(ready).ended_at, len(reminders.links)) == (NOW + 10 * DAY, 2)


async def test_an_end_that_was_announced_is_told_once_it_is_there(ready, clock, fake, reminders):
    agree(ready, "youtube", access_until=NOW + 3599, refresh_until=NOW + 8 * DAY)
    await ticks(ready, clock, DAY, 2 * DAY)
    assert len(reminders.links) == 1
    fake.consent = False
    await ticks(ready, clock, 8 * DAY, 8 * DAY + 30, 9 * DAY)
    assert len(reminders.links) == 2


async def test_an_end_that_was_none_does_not_silence_the_real_one(ready, clock, fake, reminders):
    agree(ready, "youtube", access_until=NOW + 3599, refresh_until=NOW + 20 * DAY)
    fake.consent = False
    await ticks(ready, clock, DAY, DAY + 30)
    fake.consent = True
    await ticks(ready, clock, 2 * DAY, 13 * DAY - 1)
    assert len(reminders.links) == 1
    await ticks(ready, clock, 13 * DAY)
    assert len(reminders.links) == 2


@pytest.mark.parametrize(
    ("kind", "answer"),
    [
        ("channels", httpx.Response(200, json={})),
        ("channels", refusal(401, "youtubeSignupRequired")),
        ("channels", refusal(403, "authenticatedUserAccountClosed")),
        ("video", refusal(403, "authenticatedUserAccountSuspended")),
    ],
)
async def test_a_channel_that_is_gone_ends_like_a_consent(ready, clock, fake, kind, answer):
    store_video(ready, "po_1", "video-1")
    fake.answer(kind, answer)
    await ticks(ready, clock, DAY)
    assert (grant_of(ready).ended_at, ids_of(ready, "po_1")) == (NOW + DAY, KNOWN)


@pytest.mark.parametrize(
    ("kind", "answer"),
    [
        ("refresh", httpx.Response(401, json={"error": "invalid_client"})),
        ("channels", refusal(403, "quotaExceeded")),
        ("channels", httpx.ReadTimeout("no answer")),
        ("video", refusal(503, "backendError")),
        ("video", httpx.Response(200, json={})),
    ],
)
async def test_a_failure_deletes_nothing_and_waits_for_the_next_day(
    ready, clock, fake, reminders, caplog, kind, answer
):
    store_video(ready, "po_1", "video-1")
    fake.answer(kind, answer)
    await ticks(ready, clock, DAY, DAY + HOUR)
    assert fake.kinds.count(kind) == 1
    assert (grant_of(ready).ended_at, ids_of(ready, "po_1")) == (None, KNOWN)
    (warning,) = [message for message in caplog.messages if message.startswith("Not ")]
    assert warning.startswith("Not checked tenant=acme channel=youtube: YouTube ")
    await ticks(ready, clock, 2 * DAY)
    assert (ids_of(ready, "po_1"), reminders.links) == (FORGOTTEN, [])


async def test_one_channel_does_not_keep_the_others_waiting(ready, clock, fake):
    agree(ready, "youtube", tenant="studio", access_until=NOW + 3599)
    fake.answer("refresh", httpx.Response(400, json={"error": "invalid_grant"}))
    await ticks(ready, clock, DAY)
    assert fake.kinds == ["refresh", "refresh", "channels"]
    assert [grant_of(ready, tenant).ended_at for tenant in ("acme", "studio")] == [NOW + DAY, None]


@pytest.mark.parametrize("tenant", ["quiet", "gone"])
async def test_a_tenant_that_may_not_publish_is_looked_after_as_well(
    with_apps, clock, fake, reminders, tenant
):
    agree(with_apps, "youtube", tenant=tenant, access_until=NOW + 3599)
    store_video(with_apps, "po_1", "video-1", tenant=tenant)
    fake.videos["video-1"] = b""
    await ticks(with_apps, clock, DAY)
    assert fake.kinds == ["refresh", "channels", "video"]
    fake.consent = False
    await ticks(with_apps, clock, 2 * DAY, 2 * DAY + 30, 2 * DAY + WEEK)
    assert grant_of(with_apps, tenant) is None
    assert ids_of(with_apps, "po_1", tenant) == FORGOTTEN
    assert reminders.links == []


async def test_a_channel_that_was_disconnected_leaves_no_video_behind(ready, clock, fake):
    agree(ready, "youtube", tenant="studio")
    store_video(ready, "po_1", "video-1")
    store_video(ready, "po_2", "video-1", tenant="studio")
    with stored(ready) as store:
        store.withdraw("acme", "youtube")
    await ticks(ready, clock, 0)
    assert (ids_of(ready, "po_1"), ids_of(ready, "po_2", "studio")) == (FORGOTTEN, KNOWN)
    assert fake.calls == []


async def test_without_an_app_nobody_can_be_asked(ready, clock, fake, caplog):
    config = ready.model_copy(update={"youtube_client_id": "", "youtube_client_secret": ""})
    await ticks(config, clock, DAY)
    assert (
        "Not checked tenant=acme channel=youtube: This service has no app at YouTube."
        in caplog.messages
    )
    assert (grant_of(ready).ended_at, fake.calls) == (None, [])

import asyncio
import logging
from dataclasses import replace

import httpx
import pytest

from app import scheduler as scheduler_module
from app.notify import Notifier
from app.request_id import request_id_var
from app.scheduler import MAYBE_OUT
from tests.conftest import (
    HOUR,
    KEPT,
    NOW,
    bearer,
    connect,
    post_of,
    running,
    settled,
    store_post,
    stored,
    write_tenants_file,
)
from tests.fake_graph import INSTAGRAM_ID, PAGE_TOKEN, TOKEN, failure

pytestmark = pytest.mark.usefixtures("no_delays", "fake_assets")

ACME = bearer("acme-key")
LOST = httpx.ReadTimeout("no answer")


def read_post(config, post_id="po_1"):
    with stored(config) as store:
        return store.post("acme", post_id)


def states(post):
    return {target.channel: target.status for target in post.targets}


def lines(caplog, start):
    return [
        record.getMessage() for record in caplog.records if record.getMessage().startswith(start)
    ]


@pytest.fixture
def ready(config):
    connect(config, "acme")
    return config


async def test_a_post_goes_out_once_when_it_is_due(ready, clock, fake, caplog):
    caplog.set_level(logging.INFO)
    store_post(ready, post_of(publish_at=NOW + HOUR, slides=3))
    async with running(ready, clock) as client:
        scheduler = client.app.state.scheduler
        clock.now += HOUR - 1
        scheduler.tick()
        await settled(client)
        assert fake.calls == []
        clock.now += 1
        scheduler.tick()
        scheduler.tick()
        await settled(client)
        scheduler.tick()
        await settled(client)
    assert (fake.kinds.count("media_publish"), fake.kinds.count("feed")) == (1, 1)
    assert states(read_post(ready)) == {"instagram": "published", "facebook": "published"}
    assert sorted(lines(caplog, "Published tenant=")) == [
        "Published tenant=acme channel=facebook post=po_1",
        "Published tenant=acme channel=instagram post=po_1",
    ]
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_a_channel_that_fails_does_not_stop_the_other(ready, clock, fake, caplog):
    fake.answer("media", failure(400, 9004, "Only photo or video can be accepted"))
    store_post(ready, post_of())
    async with running(ready, clock) as client:
        await settled(client)
    post = read_post(ready)
    assert states(post) == {"instagram": "failed", "facebook": "published"}
    message = (
        "Meta rejected the request (HTTP 400, code 9004): Only photo or video can be accepted."
    )
    assert post.target("instagram").error == message
    assert post.target("facebook").error is None
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert [record.getMessage() for record in warnings] == [
        f"Not published tenant=acme channel=instagram post=po_1 status=failed: {message}"
    ]


@pytest.mark.parametrize(
    ("minutes", "status"), [(1, "published"), (60, "published"), (61, "failed")]
)
async def test_a_missed_time_is_made_up_for_within_the_tolerance(
    ready, clock, fake, minutes, status
):
    store_post(ready, post_of(publish_at=NOW - minutes * 60))
    async with running(ready, clock) as client:
        await settled(client)
    post = read_post(ready)
    assert states(post) == {"instagram": status, "facebook": status}
    if status == "failed":
        assert fake.calls == []
        expected = "The service could not publish the post within 60 minutes after it was due."
        assert {target.error for target in post.targets} == {expected}


async def test_after_a_crash_before_the_request_the_post_goes_out(ready, clock, fake):
    taken = {"status": "publishing"}
    store_post(ready, post_of(publish_at=NOW - 60), instagram=taken, facebook=taken)
    async with running(ready, clock) as client:
        await settled(client)
    assert states(read_post(ready)) == {"instagram": "published", "facebook": "published"}
    assert (fake.kinds.count("media_publish"), fake.kinds.count("photos")) == (1, 1)


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (["PUBLISHED"], "published"),
        (["FINISHED", "PUBLISHED"], "published"),
        (["FINISHED"], "unknown"),
        (["ERROR"], "unknown"),
        (["EXPIRED"], "unknown"),
    ],
)
async def test_after_a_crash_during_the_request_nothing_is_sent_again(
    ready, clock, fake, caplog, status, outcome
):
    caplog.set_level(logging.INFO)
    fake.statuses["container-9"] = status
    sent = {"status": "publishing", "committed_at": NOW - 60}
    store_post(
        ready,
        post_of(publish_at=NOW - 60),
        instagram=sent | {"container_id": "container-9"},
        facebook=sent,
    )
    async with running(ready, clock) as client:
        await settled(client)
        client.app.state.scheduler.tick()
        await settled(client)
    post = read_post(ready)
    assert states(post) == {"instagram": outcome, "facebook": "unknown"}
    assert set(fake.kinds) == {"status_code"}
    error = post.target("facebook").error
    assert error == f"The service stopped while it published. {MAYBE_OUT}"
    published = ["Published tenant=acme channel=instagram post=po_1"]
    assert lines(caplog, "Published tenant=") == (published if outcome == "published" else [])


async def test_a_container_that_cannot_be_asked_for_stays_unknown(ready, clock, fake):
    fake.answer("status_code", *[LOST] * 20)
    sent = {"status": "publishing", "committed_at": NOW - 60, "container_id": "container-9"}
    store_post(ready, post_of(channels=["instagram"]), instagram=sent)
    async with running(ready, clock) as client:
        await settled(client)
    assert states(read_post(ready)) == {"instagram": "unknown"}
    assert set(fake.kinds) == {"status_code"}


@pytest.mark.parametrize("channel", ["instagram", "facebook"])
@pytest.mark.parametrize("slides", [1, 2])
@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (LOST, "unknown"),
        (failure(500, 2), "unknown"),
        (failure(400, -1, error_subcode=2207001), "unknown"),
        (failure(400, 9007, "The media is not ready"), "failed"),
        (failure(400, 4, "Request limit reached", is_transient=True), "failed"),
    ],
)
async def test_the_request_that_publishes_is_never_repeated(
    ready, clock, fake, channel, slides, answer, status
):
    kind = {"instagram": "media_publish", "facebook": "photos" if slides == 1 else "feed"}[channel]
    fake.answer(kind, answer)
    store_post(ready, post_of(channels=[channel], slides=slides))
    async with running(ready, clock) as client:
        await settled(client)
        for _ in range(3):
            clock.now += 30
            client.app.state.scheduler.tick()
            await settled(client)
    # And neither does the next start.
    async with running(ready, clock) as client:
        await settled(client)
    assert fake.kinds.count(kind) == 1
    target = read_post(ready).target(channel)
    assert target.status == status
    assert target.error.endswith(MAYBE_OUT) is (status == "unknown")


async def test_a_lost_answer_counts_as_published_when_the_container_says_so(ready, clock, fake):
    fake.answer("media_publish", LOST)
    fake.statuses["container-1"] = ["FINISHED", "FINISHED", "PUBLISHED"]
    store_post(ready, post_of(channels=["instagram"]))
    async with running(ready, clock) as client:
        await settled(client)
    target = read_post(ready).target("instagram")
    assert (target.status, target.published_id, target.permalink) == ("published", None, None)
    assert target.published_at == NOW


@pytest.mark.parametrize(
    ("channel", "kind", "container"),
    [("instagram", "media_publish", "container-1"), ("facebook", "photos", None)],
)
async def test_the_marker_is_stored_before_the_request_goes_out(
    ready, clock, fake, channel, kind, container
):
    store_post(ready, post_of(channels=[channel]))
    arrived, go_on = fake.hold(kind)
    async with running(ready, clock) as client:
        await arrived.wait()
        target = read_post(ready).target(channel)
        assert (target.status, target.committed_at) == ("publishing", NOW)
        assert target.container_id == container
        go_on.set()
        await settled(client)
    assert states(read_post(ready)) == {channel: "published"}


async def test_a_stop_before_the_request_leaves_the_post_to_the_next_start(ready, clock, fake):
    store_post(ready, post_of())
    in_instagram, let_instagram = fake.hold("status_code")
    in_facebook, let_facebook = fake.hold("access_token")
    async with running(ready, clock):
        await in_instagram.wait()
        await in_facebook.wait()
    post = read_post(ready)
    assert states(post) == {"instagram": "publishing", "facebook": "publishing"}
    assert {target.committed_at for target in post.targets} == {None}
    assert "media_publish" not in fake.kinds and "photos" not in fake.kinds

    let_instagram.set()
    let_facebook.set()
    async with running(ready, clock) as client:
        await settled(client)
    assert states(read_post(ready)) == {"instagram": "published", "facebook": "published"}
    assert (fake.kinds.count("media_publish"), fake.kinds.count("photos")) == (1, 1)


async def test_a_stop_during_the_request_waits_for_its_outcome(ready, clock, fake):
    store_post(ready, post_of(channels=["facebook"]))
    arrived, go_on = fake.hold("photos")

    async def answer_later():
        await asyncio.sleep(0.05)
        go_on.set()

    async with running(ready, clock):
        await arrived.wait()
        answering = asyncio.create_task(answer_later())
    await answering
    target = read_post(ready).target("facebook")
    assert (target.status, target.published_at) == ("published", NOW)
    assert fake.kinds.count("photos") == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("switched off", "Publishing is not enabled for this tenant."),
        ("gone from the file", "Publishing is not enabled for this tenant."),
        ("disconnected", "Instagram is not connected for this tenant."),
        ("without instagram", "Instagram is not connected for this tenant."),
    ],
)
async def test_what_changed_until_the_time_comes_is_respected(ready, clock, fake, change, message):
    store_post(ready, post_of(channels=["instagram"]))
    if change == "switched off":
        write_tenants_file(ready.tenants_file, {"acme": {"api_keys": [], "publish": False}})
    elif change == "gone from the file":
        write_tenants_file(ready.tenants_file, {"studio": {"api_keys": [], "publish": True}})
    elif change == "disconnected":
        with stored(ready) as store:
            store.disconnect("acme")
    else:
        connect(ready, "acme", instagram_id=None)
    async with running(ready, clock) as client:
        await settled(client)
    target = read_post(ready).target("instagram")
    assert (target.status, target.error) == ("failed", message)
    assert fake.calls == []


async def test_a_post_goes_to_the_account_that_is_connected_when_it_is_due(ready, clock, fake):
    store_post(ready, post_of(publish_at=NOW + HOUR, channels=["instagram"]))
    async with running(ready, clock) as client:
        connect(ready, "acme", instagram_id="555")
        clock.now += HOUR
        client.app.state.scheduler.tick()
        await settled(client)
    assert [call.path for call in fake.calls if call.kind == "media"] == ["555/media"]
    assert INSTAGRAM_ID not in "".join(call.path for call in fake.calls)


async def test_a_fault_of_the_service_leaves_a_status_and_a_trace(
    ready, clock, fake, monkeypatch, caplog
):
    async def broken(self, *arguments):
        raise ValueError("a bug")

    monkeypatch.setattr(scheduler_module.meta.Instagram, "prepare", broken)
    monkeypatch.setattr(scheduler_module.meta.Facebook, "publish", broken)
    store_post(ready, post_of())
    async with running(ready, clock) as client:
        await settled(client)
    post = read_post(ready)
    assert states(post) == {"instagram": "failed", "facebook": "unknown"}
    assert post.target("instagram").error == "The service failed before it published anything."
    assert post.target("facebook").error == f"The service failed while it published. {MAYBE_OUT}"
    assert len([record for record in caplog.records if record.exc_info]) == 2


async def test_the_scheduler_outlives_a_failure(ready, clock, fake, monkeypatch, caplog):
    monkeypatch.setattr(scheduler_module, "INTERVAL_S", 0.0)
    async with running(ready, clock) as client:
        store = client.app.state.store
        claim_due, failures = store.claim_due, [OSError("disk"), OSError("disk")]

        def sometimes(now):
            if failures:
                raise failures.pop()
            return claim_due(now)

        monkeypatch.setattr(store, "claim_due", sometimes)
        store_post(ready, post_of(channels=["facebook"]))
        async with asyncio.timeout(5):
            while states(read_post(ready)) != {"facebook": "published"}:
                await asyncio.sleep(0)
    assert "The scheduler failed and looks again" in caplog.text


class Mails:
    """Takes the place of the notifier. It fails as often as told."""

    def __init__(self):
        self.told = []
        self.failures = 0

    async def tell(self, notifier, claim, connection):
        if self.failures:
            self.failures -= 1
            raise OSError("team@acme.example refused")
        target = claim.target
        self.told.append((claim.post.id, claim.channel, target.status, connection.notify))


@pytest.fixture
def mails(monkeypatch):
    taken = Mails()

    async def tell(self, claim, connection):
        await taken.tell(self, claim, connection)

    monkeypatch.setattr(Notifier, "tell", tell)
    return taken


async def test_a_failure_is_told_once(ready, clock, fake, mails):
    fake.answer("media_publish", LOST)
    fake.answer("photos", failure(400, 100, "No"))
    store_post(ready, post_of())
    for _ in range(2):
        async with running(ready, clock) as client:
            await settled(client)
            client.app.state.scheduler.tick()
            await settled(client)
    assert sorted(mails.told) == [
        ("po_1", "facebook", "failed", "team@acme.example"),
        ("po_1", "instagram", "unknown", "team@acme.example"),
    ]
    assert {target.notified_at for target in read_post(ready).targets} == {NOW}


async def test_a_mail_that_does_not_go_out_is_tried_again_after_a_pause(
    ready, clock, fake, mails, caplog
):
    fake.answer("photos", failure(400, 100, "No"))
    store_post(ready, post_of(channels=["facebook"]))
    mails.failures = 2
    tried = []
    async with running(ready, clock) as client:
        await settled(client)
        for _ in range(60):
            left = mails.failures
            clock.now += 60
            client.app.state.scheduler.tick()
            await settled(client)
            if mails.failures != left or mails.told:
                tried.append((clock.now - NOW) // 60)
            if mails.told:
                break
    assert tried == [10, 30]
    warnings = lines(caplog, "No mail went out")
    assert warnings == ["No mail went out about tenant=acme post=po_1: OSError"] * 2


async def test_what_was_not_told_before_a_stop_is_told_after_the_start(ready, clock, mails):
    store_post(ready, post_of(channels=["facebook"]), facebook={"status": "failed", "error": "No."})
    async with running(ready, clock) as client:
        await settled(client)
    assert mails.told == [("po_1", "facebook", "failed", "team@acme.example")]


async def test_without_a_connection_nobody_is_left_to_tell(ready, clock, mails):
    store_post(ready, post_of(channels=["facebook"]))
    with stored(ready) as store:
        store.disconnect("acme")
    async with running(ready, clock) as client:
        await settled(client)
    assert mails.told == []
    assert read_post(ready).target("facebook").notified_at == NOW


async def test_the_log_holds_no_secret_no_text_and_no_url(ready, clock, fake, caplog):
    caplog.set_level(logging.DEBUG)
    fake.answer("media", LOST, failure(400, 190, f"Malformed token {TOKEN} at {KEPT}"))
    fake.answer("feed", LOST)
    store_post(ready, post_of(slides=2))
    store_post(ready, replace(post_of("po_2"), text="Another text"))
    async with running(ready, clock) as client:
        await settled(client)
        await client.get("/v1/posts", headers=ACME)
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith(("app", "http"))
    )
    assert "Published tenant=acme" in logged and "Not published tenant=acme" in logged
    assert "MAIL=console, so no mail goes out about tenant=acme" in logged
    with stored(ready) as store:
        feed_token = store.feed_token("acme")
    secrets = (TOKEN, PAGE_TOKEN, ready.token_key, ready.assets_keep_key, feed_token)
    assert not any(secret in logged for secret in secrets)
    assert not any(part in logged for part in ("https://", "First line", "And the rest"))


async def test_the_lines_of_a_post_do_not_carry_the_id_of_the_request(ready, clock, fake, caplog):
    caplog.set_level(logging.INFO)
    seen = []

    class Collect(logging.Handler):
        def emit(self, record):
            seen.append((record.getMessage(), request_id_var.get()))

    handler = Collect()
    logging.getLogger("app").addHandler(handler)
    try:
        async with running(ready, clock) as client:
            body = {
                "text": "Hello",
                "channels": ["facebook"],
                "media": ["https://files.example/o/acme/1/card.png"],
            }
            response = await client.post("/v1/posts", json=body, headers=ACME)
            await settled(client)
    finally:
        logging.getLogger("app").removeHandler(handler)
    ids = {message.split()[0]: request_id for message, request_id in seen}
    assert ids["Post"] == response.headers["X-Request-Id"]
    assert ids["Published"] == "-"

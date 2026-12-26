import asyncio

import pytest

from app.notify import Notifier
from tests.conftest import DAY, HOUR, NOW, agree, bearer, running, settled, stored

pytestmark = pytest.mark.usefixtures("no_delays")

ACME = bearer("acme-key")


async def ask_for_limits(client):
    answer = await client.get("/v1/channels/tiktok", headers=ACME)
    return answer.status_code, answer.json()


@pytest.mark.parametrize(("left", "renewals"), [(HOUR, 0), (HOUR - 1, 1), (-DAY, 1)])
async def test_a_token_is_renewed_before_it_runs_out(with_apps, clock, platforms, left, renewals):
    agree(with_apps, "tiktok", access_until=NOW + left)
    async with running(with_apps, clock) as client:
        for _ in range(2):
            assert (await ask_for_limits(client))[0] == 200
    assert platforms.tiktok.kinds.count("refresh") == renewals
    if renewals:
        with stored(with_apps) as store:
            tokens = store.tokens("acme", "tiktok")
        assert (tokens.access, tokens.refresh) == ("act.1", "rft.1")
        assert platforms.tiktok.calls[-1].request.headers["access-token"] == "act.1"


async def test_a_refresh_token_is_used_once_however_many_ask(with_apps, clock, platforms):
    agree(with_apps, "tiktok", access_until=NOW)
    arrived, go_on = platforms.tiktok.hold("refresh")
    async with running(with_apps, clock) as client:
        asking = [asyncio.create_task(ask_for_limits(client)) for _ in range(3)]
        await arrived.wait()
        await asyncio.sleep(0.01)
        go_on.set()
        assert {status for status, _ in await asyncio.gather(*asking)} == {200}
    assert platforms.tiktok.kinds.count("refresh") == 1


async def test_a_stop_waits_for_the_new_tokens(with_apps, clock, platforms):
    agree(with_apps, "tiktok", access_until=NOW)
    arrived, go_on = platforms.tiktok.hold("refresh")

    async def answer_later():
        await asyncio.sleep(0.05)
        go_on.set()

    async with running(with_apps, clock) as client:
        asking = asyncio.create_task(ask_for_limits(client))
        await arrived.wait()
        asking.cancel()
        answering = asyncio.create_task(answer_later())
    await answering
    with stored(with_apps) as store:
        assert store.tokens("acme", "tiktok").refresh == "rft.1"


async def test_tokens_of_an_account_that_was_replaced_are_not_stored(with_apps, clock, platforms):
    agree(with_apps, "tiktok", access_until=NOW)
    arrived, go_on = platforms.tiktok.hold("refresh")
    async with running(with_apps, clock) as client:
        asking = asyncio.create_task(ask_for_limits(client))
        await arrived.wait()
        agree(with_apps, "tiktok", access="act.new", refresh="rft.new")
        go_on.set()
        await asking
    with stored(with_apps) as store:
        assert store.tokens("acme", "tiktok").refresh == "rft.new"


async def test_without_an_app_an_account_cannot_be_opened(with_apps, clock, platforms):
    agree(with_apps, "tiktok")
    config = with_apps.model_copy(update={"tiktok_client_id": "", "tiktok_client_secret": ""})
    async with running(config, clock) as client:
        status, body = await ask_for_limits(client)
    assert (status, body["error"]) == (404, "This service has no app at TikTok.")


class Reminders:
    def __init__(self):
        self.links = []
        self.failures = 0


@pytest.fixture
def reminders(monkeypatch):
    taken = Reminders()

    async def remind(self, grant, link):
        if taken.failures:
            taken.failures -= 1
            raise OSError("team@acme.example refused")
        taken.links.append((grant.tenant, grant.channel, grant.notify, link))

    monkeypatch.setattr(Notifier, "remind", remind)
    return taken


async def ticks(config, clock, *moments):
    async with running(config, clock) as client:
        for moment in moments:
            clock.now = NOW + moment
            client.app.state.scheduler.tick()
            await settled(client)


async def test_who_connected_an_account_is_reminded_once(with_apps, clock, platforms, reminders):
    agree(with_apps, "linkedin")
    await ticks(with_apps, clock, 0, 53 * DAY - 1)
    assert reminders.links == []
    await ticks(with_apps, clock, 53 * DAY, 53 * DAY + HOUR)
    await ticks(with_apps, clock, 59 * DAY)
    ((tenant, channel, address, link),) = reminders.links
    assert (tenant, channel, address) == ("acme", "linkedin", "team@acme.example")
    # The link of the mail connects the account again, and from then on it all starts over.
    clock.now = NOW + 53 * DAY + 2 * HOUR
    async with running(with_apps, clock) as client:
        query = {"state": link.state, "code": "the-code"}
        assert (await client.get("/connect/linkedin/", params=query)).status_code == 200
    with stored(with_apps) as store:
        assert store.ending(NOW + 60 * DAY, NOW + 60 * DAY) == []
        assert len(store.ending(NOW + 200 * DAY, NOW + 200 * DAY)) == 1


async def test_a_consent_that_never_ends_needs_no_reminder(with_apps, clock, platforms, reminders):
    agree(with_apps, "youtube")
    await ticks(with_apps, clock, 0, 1000 * DAY)
    assert reminders.links == []


async def test_a_consent_for_a_few_days_is_not_followed_by_a_mail_at_once(
    with_apps, clock, platforms, reminders
):
    agree(with_apps, "youtube", refresh_until=NOW + 7 * DAY)
    await ticks(with_apps, clock, 0, DAY - 1)
    assert reminders.links == []
    await ticks(with_apps, clock, DAY)
    assert len(reminders.links) == 1


async def test_a_reminder_that_does_not_go_out_is_tried_again(
    with_apps, clock, platforms, reminders, caplog
):
    agree(with_apps, "linkedin", access_until=NOW + 5 * DAY, at=NOW - 2 * DAY)
    reminders.failures = 1
    await ticks(with_apps, clock, 0, 60, 599, 600, 1200)
    assert len(reminders.links) == 1
    warnings = [line for line in caplog.messages if line.startswith("No mail went out")]
    assert warnings == ["No mail went out about tenant=acme channel=linkedin: OSError"]
    (*_, link) = reminders.links[0]
    with stored(with_apps) as store:
        assert store.link(link.state) == link


@pytest.mark.parametrize("case", ["no app", "publishing is off"])
async def test_nobody_is_reminded_of_what_cannot_be_used(
    with_apps, clock, platforms, reminders, case
):
    tenant = "quiet" if case == "publishing is off" else "acme"
    without = {"linkedin_client_id": "", "linkedin_client_secret": ""}
    config = with_apps.model_copy(update=without if case == "no app" else {})
    agree(config, "linkedin", tenant=tenant, access_until=NOW + DAY, at=NOW - 2 * DAY)
    await ticks(config, clock, 0)
    assert reminders.links == []

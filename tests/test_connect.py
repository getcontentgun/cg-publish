import asyncio
import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.store import LINK_S
from tests.conftest import ACCOUNTS, NOW, agree, bearer, running, stored
from tests.fake_tiktok import OPEN_ID, refusal

pytestmark = pytest.mark.usefixtures("no_delays")

ACME = bearer("acme-key")
CHANNELS = ("tiktok", "youtube", "linkedin")


def link_for(config, channel="tiktok", tenant="acme", now=NOW):
    with stored(config) as store:
        return store.new_link(tenant, channel, "team@acme.example", now).state


def way_back(channel, state, **query):
    return f"/connect/{channel}/", {"state": state, "code": "the-code"} | query


async def channels_of(client):
    return (await client.get("/v1/channels", headers=ACME)).json()["channels"]


@pytest.mark.parametrize("channel", CHANNELS)
async def test_a_link_connects_an_account_once(with_apps, clock, platforms, caplog, channel):
    caplog.set_level(logging.DEBUG)
    state = link_for(with_apps, channel)
    async with running(with_apps, clock) as client:
        away = await client.get(f"/connect/{channel}/{state}")
        assert away.status_code == 302
        query = parse_qs(urlsplit(away.headers["location"]).query)
        assert query["state"] == [state]
        assert query["redirect_uri"] == [f"https://api.example/connect/{channel}/"]
        assert away.headers["referrer-policy"] == "no-referrer"

        address, query = way_back(channel, state)
        page = await client.get(address, params=query)
        account_id, name = ACCOUNTS[channel]
        assert (page.status_code, name in page.text) == (200, True)
        assert "ist verbunden" in page.text and "is connected" in page.text
        assert page.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in page.headers["content-security-policy"]
        expected = {"channel": channel, "id": account_id, "name": name}
        assert await channels_of(client) == [expected]

        for again in (f"/connect/{channel}/{state}", address):
            used = await client.get(again, params=query if again == address else None)
            assert (used.status_code, "This link no longer works" in used.text) == (404, True)
        assert await channels_of(client) == [expected]
    assert f"Connected tenant=acme channel={channel}" in caplog.messages
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith(("app", "http"))
    )
    assert not any(secret in logged for secret in (state, "the-code", "secret-of-the-app"))


async def test_the_way_back_works_as_the_platforms_word_it(with_apps, clock, platforms):
    async with running(with_apps, clock) as client:
        without_slash = await client.get(
            "/connect/youtube", params={"state": link_for(with_apps, "youtube"), "code": "c"}
        )
        assert without_slash.status_code == 200
        state = link_for(with_apps)
        other_name = await client.get(
            "/connect/tiktok/", params={"state": state, "auth_code": "the-code"}
        )
        assert other_name.status_code == 200
    assert platforms.tiktok.bodies("token")[0]["auth_code"] == "the-code"


async def test_a_new_account_takes_the_place_of_the_one_before(with_apps, clock, platforms):
    agree(with_apps, "tiktok")
    with stored(with_apps) as store:
        before = store.tokens("acme", "tiktok")
    async with running(with_apps, clock) as client:
        address, query = way_back("tiktok", link_for(with_apps))
        assert (await client.get(address, params=query)).status_code == 200
        assert [channel["id"] for channel in await channels_of(client)] == [OPEN_ID]
    with stored(with_apps) as store:
        assert store.tokens("acme", "tiktok") != before


@pytest.mark.parametrize("case", ["unknown", "expired", "other channel", "replaced", "no app"])
async def test_a_link_that_does_not_count_leads_nowhere(with_apps, clock, platforms, case):
    config, channel = with_apps, "tiktok"
    state = link_for(config)
    if case == "unknown":
        state = "x" * 32
    elif case == "expired":
        clock.now += LINK_S
    elif case == "other channel":
        channel = "youtube"
    elif case == "replaced":
        link_for(config)
    else:
        config = config.model_copy(update={"tiktok_client_id": "", "tiktok_client_secret": ""})
    async with running(config, clock) as client:
        address, query = way_back(channel, state)
        for page in (
            await client.get(f"/connect/{channel}/{state}"),
            await client.get(address, params=query),
        ):
            assert page.status_code == 404
            assert "Dieser Link gilt nicht mehr" in page.text
            assert "Noch einmal versuchen" not in page.text
        assert await channels_of(client) == []
    assert platforms.tiktok.calls == platforms.youtube.calls == []


@pytest.mark.parametrize(
    ("channel", "query", "prepare", "status", "text"),
    [
        ("tiktok", {"code": "", "error": "access_denied"}, None, 400, "The consent at TikTok is"),
        ("tiktok", {}, "scope", 400, "needs every permission that TikTok shows"),
        ("youtube", {}, "no channel", 400, "The Google account has no YouTube channel."),
        ("tiktok", {}, "failure", 502, "The sign-in at TikTok failed."),
    ],
)
async def test_what_did_not_work_out_can_be_tried_again(
    with_apps, clock, platforms, caplog, channel, query, prepare, status, text
):
    caplog.set_level(logging.INFO)
    if prepare == "scope":
        platforms.tiktok.scope = "user.info.basic"
    elif prepare == "no channel":
        platforms.youtube.channels = []
    elif prepare == "failure":
        platforms.tiktok.answer("token", refusal(40110, "Bad code the-code"))
    state = link_for(with_apps, channel)
    async with running(with_apps, clock) as client:
        address, given = way_back(channel, state, **query)
        page = await client.get(address, params=given)
        assert (page.status_code, text in page.text) == (status, True)
        assert f'<a href="/connect/{channel}/{state}">Noch einmal versuchen</a>' in page.text
        assert await channels_of(client) == []
        assert (await client.get(f"/connect/{channel}/{state}")).status_code == 302
    ours = [record for record in caplog.records if record.name == "app.routers.connect"]
    (line,) = [record.getMessage() for record in ours]
    assert "tenant=acme" in line and state not in line and "the-code" not in line
    # Whoever says no has done nothing wrong.
    assert (ours[0].levelno == logging.WARNING) is (prepare is not None)


async def test_a_page_shows_a_name_as_it_is(with_apps, clock, platforms):
    platforms.youtube.channels[0]["snippet"]["title"] = '<script>alert("{x}")</script>'
    async with running(with_apps, clock) as client:
        address, query = way_back("youtube", link_for(with_apps, "youtube"))
        page = await client.get(address, params=query)
    assert "<script>" not in page.text
    assert "&lt;script&gt;alert(&quot;{x}&quot;)&lt;/script&gt;" in page.text


async def test_an_error_is_logged_only_if_it_is_a_word(with_apps, clock, platforms, caplog):
    caplog.set_level(logging.INFO)
    state = link_for(with_apps)
    async with running(with_apps, clock) as client:
        for error in ("access_denied", "a\nPublished tenant=acme"):
            address, query = way_back("tiktok", state, code="", error=error)
            await client.get(address, params=query)
    lines = [record.getMessage() for record in caplog.records if "consent" in record.getMessage()]
    start = "No consent for tenant=acme channel=tiktok: "
    assert lines == [f"{start}access_denied", f"{start}no reason given"]


async def test_a_link_that_was_replaced_on_the_way_connects_nothing(with_apps, clock, platforms):
    state = link_for(with_apps)
    arrived, go_on = platforms.tiktok.hold("token")
    async with running(with_apps, clock) as client:
        address, query = way_back("tiktok", state)
        returning = asyncio.create_task(client.get(address, params=query))
        await arrived.wait()
        # A new link takes the place of this one while its owner is on the way back.
        link_for(with_apps)
        go_on.set()
        page = await returning
        assert (page.status_code, await channels_of(client)) == (404, [])


async def test_a_platform_that_does_not_answer_is_a_page_as_well(with_apps, clock, platforms):
    platforms.linkedin.answer("token", httpx.ConnectError("no route"))
    async with running(with_apps, clock) as client:
        address, query = way_back("linkedin", link_for(with_apps, "linkedin"))
        page = await client.get(address, params=query)
    assert (page.status_code, "The sign-in at LinkedIn failed." in page.text) == (502, True)

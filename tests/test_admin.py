import getpass
import io
import re

import pytest

from app import admin
from app.crypto import Vault
from app.store import LINK_S, Store, Target
from tests.conftest import (
    APPS,
    NOW,
    TOKEN_KEY,
    agree,
    connection_of,
    post_of,
    settings_for,
)
from tests.fake_graph import INSTAGRAM_ID, PAGE_ID, TOKEN, failure
from tests.fake_linkedin import MEMBER_ID
from tests.fake_tiktok import OPEN_ID, refusal
from tests.fake_youtube import CHANNEL_ID

pytestmark = pytest.mark.usefixtures("no_delays")

CONNECT = ("connect", "acme", PAGE_ID, "--notify", "team@acme.example")


@pytest.fixture
def store(config):
    opened = Store(config.data_dir / "publish.sqlite3", Vault(TOKEN_KEY))
    yield opened
    opened.close()


@pytest.fixture
def run(config, capsys, monkeypatch):
    def command(*argv, stdin=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = admin.main(argv, config)
        output = capsys.readouterr()
        return code, output.out, output.err

    return command


def test_connect_checks_the_token_and_stores_both_accounts(run, store, fake):
    code, out, err = run(*CONNECT, stdin=f"{TOKEN}\n")
    assert (code, err) == (0, "")
    assert out == (
        f"Connected acme: Instagram acme ({INSTAGRAM_ID}), Facebook Acme GmbH ({PAGE_ID}).\n"
    )
    connection = store.connection("acme")
    assert connection.connected_at > 1_766_500_000
    assert connection == connection_of("acme", connected_at=connection.connected_at)
    assert store.token("acme") == TOKEN
    assert fake.kinds == ["name", "access_token"]


def test_connect_says_when_there_is_only_facebook(run, store, fake):
    fake.page = {"name": "Acme GmbH", "id": PAGE_ID}
    code, out, _ = run(*CONNECT, stdin=TOKEN)
    assert code == 0
    assert "sees no Instagram account" in out
    assert [channel.channel for channel in store.connection("acme").channels] == ["facebook"]


def test_connect_says_when_publishing_is_off(run, fake):
    code, out, _ = run("connect", "quiet", PAGE_ID, "--notify", "a@b.example", stdin=TOKEN)
    assert code == 0
    assert "publishing is off for quiet" in out


@pytest.mark.parametrize(("before", "told"), [(PAGE_ID, False), ("42", True), (None, True)])
def test_connect_says_when_scheduled_posts_change_their_account(run, store, fake, before, told):
    if before is not None:
        store.connect(connection_of("acme", page_id=before), "old-token")
    store.add_post(post_of("po_1"), NOW)
    code, out, _ = run(*CONNECT, stdin=TOKEN)
    assert code == 0
    assert ("1 scheduled post of acme will go to these accounts" in out) is told


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("connect", "nobody", PAGE_ID, "--notify", "a@b.example"), "Known are acme, quiet"),
        (("connect", "acme", "acme.page", "--notify", "a@b.example"), "number of the Facebook"),
        (("connect", "acme", PAGE_ID, "--notify", "nobody"), "must be a mail address"),
    ],
)
def test_connect_checks_its_arguments_before_it_asks_for_the_token(run, fake, argv, message):
    code, out, err = run(*argv, stdin="")
    assert (code, out, fake.calls) == (1, "", [])
    assert err.startswith("admin: ") and message in err


@pytest.mark.parametrize(
    ("stdin", "message"),
    [("", "No token came in"), ("\n", "No token came in"), ("a b", "no token")],
)
def test_connect_refuses_what_is_no_token(run, store, fake, stdin, message):
    code, _, err = run(*CONNECT, stdin=stdin)
    assert code == 1 and message in err
    assert fake.calls == [] and store.connection("acme") is None


def test_a_token_that_meta_refuses_is_neither_stored_nor_shown(run, store, fake):
    store.connect(connection_of("acme"), "the-token-before")
    fake.answer("name", failure(400, 190, f"Malformed access token {TOKEN}"))
    code, out, err = run(*CONNECT, stdin=TOKEN)
    assert (code, out) == (1, "")
    assert "code 190): Malformed access token [redacted]." in err
    assert store.token("acme") == "the-token-before"


def test_a_token_that_may_not_act_as_the_page_is_not_stored(run, store, fake):
    fake.page_token = None
    code, out, err = run(*CONNECT, stdin=TOKEN)
    assert (code, out) == (1, "")
    assert "Meta gave no token of the page. The system user needs the right" in err
    assert store.connection("acme") is None


def test_at_a_terminal_the_token_is_asked_for_without_an_echo(monkeypatch):
    terminal = io.StringIO()
    terminal.isatty = lambda: True
    monkeypatch.setattr("sys.stdin", terminal)
    monkeypatch.setattr(getpass, "getpass", lambda prompt: f" {TOKEN} ")
    assert admin.read_token() == TOKEN


def test_list_shows_every_tenant_that_is_connected_or_switched_on(run, store):
    assert run("list") == (
        0,
        "acme: not connected; publishing is on\nstudio: not connected; publishing is on\n",
        "",
    )
    store.connect(connection_of("acme"), TOKEN)
    store.connect(connection_of("gone"), TOKEN)
    store.connect(connection_of("quiet", instagram_id=None), TOKEN)
    code, out, _ = run("list")
    accounts = f"Instagram acme ({INSTAGRAM_ID}), Facebook Acme GmbH ({PAGE_ID})"
    since = "notifies team@acme.example; connected 2025-12-23"
    assert code == 0
    assert out.splitlines() == [
        f"acme: {accounts}; {since}; publishing is on",
        f"gone: {accounts}; {since}; not in the tenants file",
        f"quiet: Facebook Acme GmbH ({PAGE_ID}); {since}; publishing is off",
        "studio: not connected; publishing is on",
    ]


def test_disconnect_deletes_the_token_and_warns_about_scheduled_posts(run, store):
    store.connect(connection_of("acme"), TOKEN)
    store.add_post(post_of("po_1"), NOW)
    store.add_post(post_of("po_2"), NOW)
    code, out, _ = run("disconnect", "acme")
    assert code == 0
    assert "2 scheduled posts of acme will fail" in out
    assert store.connection("acme") is None
    assert run("disconnect", "acme") == (1, "", "admin: Tenant 'acme' is not connected.\n")


@pytest.fixture
def run_with_apps(run, config, monkeypatch):
    for name, value in APPS.items():
        monkeypatch.setattr(config, name, value)
    return run


def test_link_prints_what_the_owner_of_an_account_opens(run_with_apps, store):
    code, out, err = run_with_apps("link", "acme", "linkedin", "--notify", "team@acme.example")
    assert (code, err) == (0, "")
    told, address = out.splitlines()
    assert told.startswith(
        "Whoever opens this link and agrees at LinkedIn connects their account to acme. It works "
        "once and until 20"
    )
    start, state = address.rsplit("/", 1)
    assert (start, len(state)) == ("https://api.example/connect/linkedin", 32)
    link = store.link(state)
    assert (link.tenant, link.channel, link.notify) == ("acme", "linkedin", "team@acme.example")
    assert link.expires_at > NOW - 365 * 24 * 3600 + LINK_S
    _, out, _ = run_with_apps("link", "quiet", "linkedin", "--notify", "a@b.example")
    assert "publishing is off for quiet" in out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("nobody", "tiktok", "--notify", "a@b.example"), "Known are acme, quiet"),
        (("acme", "tiktok", "--notify", "nobody"), "must be a mail address"),
        (
            ("acme", "tiktok", "--notify", "a@b.example"),
            "This service has no app at TikTok. Its id",
        ),
    ],
)
def test_link_says_why_there_is_none(run, argv, message):
    code, out, err = run("link", *argv)
    assert (code, out, message in err) == (1, "", True)


def test_list_shows_every_account_and_how_long_it_lasts(run_with_apps, config, store):
    store.connect(connection_of("acme"), TOKEN)
    for channel in ("linkedin", "youtube", "tiktok"):
        agree(config, channel)
    accounts = f"Instagram acme ({INSTAGRAM_ID}), Facebook Acme GmbH ({PAGE_ID})"
    since = "notifies team@acme.example; connected 2026-12-24"
    assert run_with_apps("list")[1].splitlines()[0] == (
        f"acme: {accounts}; notifies team@acme.example; connected 2025-12-23; "
        f"TikTok acme ({OPEN_ID}); {since}; "
        f"YouTube Acme Films ({CHANNEL_ID}); {since}; "
        f"LinkedIn Ada Acme ({MEMBER_ID}); {since}; lasts until 2027-02-22; publishing is on"
    )


def test_list_shows_until_when_an_ended_consent_can_be_renewed(run_with_apps, config, store):
    agree(config, "youtube", refresh_until=NOW)
    store.update_grant(store.grants("acme")[0], ended_at=NOW)
    assert run_with_apps("list")[1].splitlines()[0] == (
        f"acme: YouTube Acme Films ({CHANNEL_ID}); notifies team@acme.example; connected "
        "2026-12-24; its consent has ended, so it is deleted on 2026-12-31; publishing is on"
    )


def test_disconnect_ends_one_account_and_its_consent(run_with_apps, config, store, platforms):
    store.connect(connection_of("acme"), TOKEN)
    agree(config, "tiktok")
    agree(config, "youtube")
    store.add_post(post_of("po_1", channels=["tiktok"]), NOW)
    store.add_post(post_of("po_2", channels=["youtube"]), NOW)
    code, out, _ = run_with_apps("disconnect", "acme", "tiktok")
    assert (code, out) == (
        0,
        "Disconnected TikTok of acme and deleted its tokens.\n"
        "Note: 1 scheduled post of acme will fail without a connection.\n",
    )
    assert [grant.channel for grant in store.grants("acme")] == ["youtube"]
    assert store.connection("acme") is not None
    assert platforms.tiktok.kinds == ["revoke"]
    assert run_with_apps("disconnect", "acme", "tiktok") == (
        1,
        "",
        "admin: Tenant 'acme' is not connected to TikTok.\n",
    )

    code, out, _ = run_with_apps("disconnect", "acme")
    assert (code, store.connected()) == (0, [])
    assert (
        "Disconnected YouTube of acme and deleted its tokens.\n"
        "The service deletes the ids of its videos as well, so there are no more numbers.\n"
    ) in out
    assert platforms.youtube.bodies("revoke") == [{"token": "refresh-token-of-the-test-suite"}]


@pytest.mark.parametrize(
    ("channel", "reason"),
    [
        ("tiktok", "TikTok rejected the request (code 40002): No."),
        ("linkedin", "LinkedIn lets members do that in the settings of their account only."),
    ],
)
def test_disconnect_says_when_the_consent_is_still_there(
    run_with_apps, config, store, platforms, channel, reason
):
    agree(config, channel)
    platforms.tiktok.answer("revoke", refusal(40002))
    code, out, _ = run_with_apps("disconnect", "acme", channel)
    assert (code, store.grants("acme")) == (0, [])
    assert f"is still there, its owner can end it. {reason}" in out


def test_disconnect_works_without_an_app(run, config, store, platforms):
    agree(config, "tiktok")
    code, out, _ = run("disconnect", "acme", "tiktok")
    assert (code, store.grants("acme"), platforms.tiktok.calls) == (0, [], [])
    assert "This service has no app at TikTok any more." in out


def test_delete_shows_what_there_is_and_deletes_all_of_it(run_with_apps, config, store, platforms):
    store.connect(connection_of("acme"), TOKEN)
    agree(config, "youtube")
    agree(config, "linkedin")
    store.new_link("acme", "tiktok", "team@acme.example", NOW)
    store.feed_token("acme")
    store.add_post(post_of("po_1"), NOW)
    published = Target("youtube", "published")
    store.add_post(post_of("po_2", channels=["youtube"], targets=(published,)), NOW)
    store.add_post(post_of("po_3", tenant="studio"), NOW)

    code, out, err = run_with_apps("delete", "acme", stdin="acme\n")
    assert (code, err) == (0, "")
    assert out == (
        "This deletes everything that is stored about acme:\n"
        f"- Instagram acme ({INSTAGRAM_ID}), Facebook Acme GmbH ({PAGE_ID}); "
        "notifies team@acme.example; connected 2025-12-23\n"
        f"- YouTube Acme Films ({CHANNEL_ID}); notifies team@acme.example; connected 2026-12-24\n"
        f"- LinkedIn Ada Acme ({MEMBER_ID}); notifies team@acme.example; connected 2026-12-24; "
        "lasts until 2027-02-22\n"
        "- 2 posts, 1 of them scheduled, which will not go out\n"
        "- the URL of its calendar\n"
        "- 1 link to connect an account\n"
        "What is out on the platforms stays there.\n"
        "Type acme to delete it: Deleted everything about acme.\n"
        "Note: the consent at LinkedIn is still there, its owner can end it. LinkedIn lets members "
        "do that in the settings of their account only.\n"
        'Next, see "Deleting a tenant" in docs/server-setup.md of contentgun-infra:\n'
        "- bin/tenant remove acme in contentgun-templates takes it out of the tenants file and "
        "deletes its files\n"
        "- bin/backup --delete-older in contentgun-infra deletes the older backups, which still "
        "have all of it\n"
    )
    assert not any(store.rows_of("acme").values())
    assert store.rows_of("studio")["posts"] == 1
    assert platforms.youtube.bodies("revoke") == [{"token": "refresh-token-of-the-test-suite"}]
    assert run_with_apps("delete", "acme") == (
        1,
        "",
        "admin: Nothing is stored about 'acme'.\n",
    )


@pytest.mark.parametrize("typed", ["", "\n", "yes\n", "Acme\n"])
def test_delete_wants_the_name_of_the_tenant(run, config, store, platforms, typed):
    agree(config, "youtube")
    code, _, err = run("delete", "acme", stdin=typed)
    assert (code, err) == (1, "admin: That is not its name, so nothing was deleted.\n")
    assert [grant.channel for grant in store.grants("acme")] == ["youtube"]
    assert platforms.youtube.calls == []


def test_delete_ends_no_consent_while_a_post_is_on_its_way(run_with_apps, config, store, platforms):
    agree(config, "youtube")
    publishing = Target("youtube", "publishing")
    store.add_post(post_of("po_1", channels=["youtube"], targets=(publishing,)), NOW)
    code, out, err = run_with_apps("delete", "acme", stdin="acme\n")
    assert (code, "Deleted" in out) == (1, False)
    assert err.startswith("admin: A post of acme is being published, so nothing was deleted.")
    assert (len(store.grants("acme")), platforms.youtube.calls) == (1, [])


def test_delete_works_after_the_tenant_has_left_the_tenants_file(run, store):
    store.connect(connection_of("gone"), TOKEN)
    code, out, _ = run("delete", "gone", stdin="gone\n")
    assert (code, store.connected()) == (0, [])
    assert "Deleted everything about gone." in out


def test_feed_url_prints_the_same_url_until_it_is_rotated(run):
    code, first, _ = run("feed-url", "acme")
    assert code == 0
    assert re.fullmatch(r"https://files\.example/c/[\w-]{32}\.ics\n", first)
    assert run("feed-url", "acme")[1] == first
    assert run("feed-url", "acme", "--rotate")[1] != first
    assert run("feed-url", "nobody")[0] == 1


def test_backup_writes_a_copy(run, store, tmp_path):
    store.connect(connection_of("acme"), TOKEN)
    target = tmp_path / "backup.sqlite3"
    assert run("backup", str(target)) == (0, f"Wrote {target}.\n", "")
    copy = Store(target, Vault(TOKEN_KEY))
    assert copy.token("acme") == TOKEN
    copy.close()


def test_without_a_token_key_no_command_runs(tmp_path, capsys):
    assert admin.main(["list"], settings_for(tmp_path, token_key="")) == 1
    assert "TOKEN_KEY must be set" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()

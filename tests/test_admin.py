import getpass
import io
import re
import sqlite3

import pytest

from app import admin
from app.crypto import Vault
from app.store import Store
from tests.conftest import TOKEN_KEY, connection_of, settings_for
from tests.fake_graph import INSTAGRAM_ID, PAGE_ID, TOKEN, failure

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


def schedule(store, post_id, tenant):
    database = sqlite3.connect(store.path)
    with database:
        database.execute("INSERT INTO posts VALUES (?, ?, 'Text', 1, 1, 1)", (post_id, tenant))
        database.execute(
            "INSERT INTO targets (post_id, channel, status) VALUES (?, 'facebook', 'scheduled')",
            (post_id,),
        )
    database.close()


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
    schedule(store, "po_1", "acme")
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
    schedule(store, "po_1", "acme")
    schedule(store, "po_2", "acme")
    code, out, _ = run("disconnect", "acme")
    assert code == 0
    assert "2 scheduled posts of acme will fail" in out
    assert store.connection("acme") is None
    assert run("disconnect", "acme") == (1, "", "admin: Tenant 'acme' is not connected.\n")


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

import sqlite3
import stat
from dataclasses import replace

import pytest

from app import store as store_module
from app.channel import SignIn, TikTokOptions, Tokens, YouTubeOptions
from app.crypto import SealError, Vault
from app.store import (
    LINK_S,
    MIGRATIONS,
    OF_A_TENANT,
    Channel,
    Claim,
    Medium,
    Store,
    Target,
)
from tests.conftest import COVER, DAY, HOUR, KEPT, NOW, TOKEN_KEY, VIDEO, connection_of, post_of
from tests.fake_graph import INSTAGRAM_ID, PAGE_ID, TOKEN

TOKENS = Tokens("the-access-token", NOW + DAY, "the-refresh-token", NOW + 365 * DAY)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "publish.sqlite3"


@pytest.fixture
def store(path):
    opened = Store(path, Vault(TOKEN_KEY))
    yield opened
    opened.close()


def add_post(store, post_id, tenant, **targets):
    states = tuple(Target(channel, status) for channel, status in targets.items())
    store.add_post(post_of(post_id, tenant=tenant, targets=states), NOW)


def test_a_connection_comes_back_with_its_channels(store):
    store.connect(connection_of("acme"), TOKEN)
    connection = store.connection("acme")
    assert connection == connection_of("acme")
    assert connection.channels == (
        Channel("instagram", INSTAGRAM_ID, "acme"),
        Channel("facebook", PAGE_ID, "Acme GmbH"),
    )
    assert store.token("acme") == TOKEN
    assert TOKEN not in repr(connection)


def test_a_page_without_instagram_has_one_channel(store):
    store.connect(connection_of("acme", instagram_id=None, instagram_username=None), TOKEN)
    assert [channel.channel for channel in store.connection("acme").channels] == ["facebook"]


def test_connecting_again_replaces_the_connection(store):
    store.connect(connection_of("acme"), TOKEN)
    store.connect(connection_of("acme", page_id="42", notify="new@acme.example"), "another-token")
    connection = connection_of("acme", page_id="42", notify="new@acme.example")
    assert store.connections("acme") == [connection]
    assert store.token("acme") == "another-token"


def test_disconnecting_deletes_the_connection_of_that_tenant(store):
    store.connect(connection_of("acme"), TOKEN)
    store.connect(connection_of("studio"), TOKEN)
    assert store.disconnect("acme") is True
    assert store.disconnect("acme") is False
    assert (store.connection("acme"), store.token("acme")) == (None, None)
    assert store.connected() == ["studio"]


def test_no_file_holds_the_token_in_plain_text(store, path):
    store.connect(connection_of("acme"), TOKEN)
    files = list(path.parent.iterdir())
    assert {file.name for file in files} >= {"publish.sqlite3", "publish.sqlite3-wal"}
    assert not any(TOKEN.encode() in file.read_bytes() for file in files)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def grant(store, channel, tokens=TOKENS, tenant="acme", at=NOW):
    link = store.new_link(tenant, channel, "team@acme.example", at)
    assert store.grant(link, SignIn(f"{channel}-1", f"Acme at {channel}", tokens), at) is True
    return link


def test_an_account_from_the_browser_comes_back_with_its_tokens(store, path):
    store.connect(connection_of("acme"), TOKEN)
    grant(store, "youtube", Tokens("another-access-token", NOW, "another-refresh-token"))
    grant(store, "tiktok")
    assert [channel.channel for channel in store.channels("acme")] == [
        "instagram",
        "facebook",
        "tiktok",
        "youtube",
    ]
    assert store.channels("acme")[2] == Channel("tiktok", "tiktok-1", "Acme at tiktok")
    assert store.tokens("acme", "tiktok") == TOKENS
    assert store.tokens("acme", "linkedin") is None
    assert [grant.until for grant in store.grants("acme")] == [NOW + 365 * DAY, None]
    stored = b"".join(file.read_bytes() for file in path.parent.iterdir())
    assert not any(token.encode() in stored for token in (TOKENS.access, TOKENS.refresh))
    assert TOKENS.access not in repr(store.grants("acme"))


def test_a_link_works_once_and_only_the_latest_one(store):
    first = store.new_link("acme", "tiktok", "a@acme.example", NOW)
    assert first.expires_at == NOW + LINK_S
    other = store.new_link("acme", "youtube", "a@acme.example", NOW)
    second = store.new_link("acme", "tiktok", "b@acme.example", NOW)
    assert (store.link(first.state), store.link(second.state)) == (None, second)
    account = SignIn("tiktok-1", "acme", TOKENS)
    assert store.grant(first, account, NOW) is False
    assert store.grant(second, account, NOW) is True
    assert store.grant(second, account, NOW) is False
    assert (store.link(second.state), store.link(other.state)) == (None, other)
    assert [grant.notify for grant in store.grants("acme")] == ["b@acme.example"]


def test_new_tokens_are_stored_only_in_place_of_the_ones_they_came_from(store):
    grant(store, "tiktok")
    after = Tokens("new-access-token", NOW + 2 * DAY, "new-refresh-token", NOW + 365 * DAY)
    store.renew("acme", "tiktok", TOKENS, after)
    assert store.tokens("acme", "tiktok") == after
    store.renew("acme", "tiktok", TOKENS, TOKENS)
    assert store.tokens("acme", "tiktok") == after
    assert store.withdraw("acme", "tiktok") is True
    store.renew("acme", "tiktok", after, TOKENS)
    assert (store.tokens("acme", "tiktok"), store.withdraw("acme", "tiktok")) == (None, False)


def test_who_has_to_agree_again_is_named_until_they_were_told(store):
    grant(store, "youtube", Tokens("a", NOW, "r", None))
    grant(store, "linkedin", Tokens("a", NOW + 60 * DAY))
    grant(store, "tiktok", tenant="studio")

    def ending(before, connected_before=NOW):
        return [(grant.tenant, grant.channel) for grant in store.ending(before, connected_before)]

    assert ending(NOW + 60 * DAY - 1) == []
    assert ending(NOW + 60 * DAY) == [("acme", "linkedin")]
    assert ending(NOW + 365 * DAY) == [("acme", "linkedin"), ("studio", "tiktok")]
    assert ending(NOW + 365 * DAY, NOW - 1) == []
    (linkedin,) = store.grants("acme")[1:]
    store.update_grant(linkedin, reminded_at=NOW)
    assert ending(NOW + 365 * DAY) == [("studio", "tiktok")]
    grant(store, "linkedin", Tokens("a", NOW + 60 * DAY))
    assert ending(NOW + 60 * DAY) == [("acme", "linkedin")]


def test_an_account_is_checked_a_while_after_it_was_connected_or_checked(store):
    grant(store, "youtube", Tokens("a", NOW, "r"))
    grant(store, "youtube", Tokens("a", NOW, "r"), tenant="studio", at=NOW + HOUR)
    grant(store, "tiktok")

    def unchecked(before):
        return [grant.tenant for grant in store.unchecked("youtube", before)]

    assert [unchecked(NOW + moment) for moment in (-1, 0, HOUR)] == [
        [],
        ["acme"],
        ["acme", "studio"],
    ]
    (acme,) = store.unchecked("youtube", NOW)
    assert store.update_grant(acme, checked_at=NOW + DAY) is True
    assert (unchecked(NOW + DAY - 1), unchecked(NOW + DAY)) == (["studio"], ["acme", "studio"])


def test_an_account_whose_consent_has_ended_is_kept_for_a_week(store):
    grant(store, "youtube", Tokens("a", NOW, "r"))
    (connected,) = store.grants("acme")
    assert (connected.ended_at, connected.kept_until, store.lapsed(NOW + 365 * DAY)) == (
        None,
        None,
        [],
    )
    store.update_grant(connected, ended_at=NOW + DAY)
    (ended,) = store.grants("acme")
    assert (ended.ended_at, ended.kept_until) == (NOW + DAY, NOW + 8 * DAY)
    assert store.ending(NOW, NOW) == [ended]
    assert (store.lapsed(NOW + 8 * DAY - 1), store.lapsed(NOW + 8 * DAY)) == ([], [ended])


def test_an_account_that_was_connected_again_is_left_alone(store):
    grant(store, "youtube")
    (before,) = store.grants("acme")
    grant(store, "youtube", at=NOW + HOUR)
    assert store.update_grant(before, ended_at=NOW + HOUR) is False
    assert store.grants("acme")[0].ended_at is None


def test_the_ids_of_a_platform_are_found_once_nothing_is_left_to_do(store):
    states = {
        "po_1": {"status": "published"},
        "po_2": {"status": "failed"},
        "po_3": {"status": "publishing"},
        "po_4": {"status": "published", "comment_status": "publishing"},
        "po_5": {"status": "published", "container_id": None},
    }
    for tenant in ("acme", "studio"):
        for post_id, columns in states.items():
            post = post_of(f"{tenant}_{post_id}", tenant=tenant, channels=["youtube", "tiktok"])
            store.add_post(post, NOW)
            for channel in ("youtube", "tiktok"):
                store.update_target(Claim(post, channel), NOW, **{"container_id": "1"} | columns)
    grant(store, "youtube", tenant="studio")

    def ids(claims):
        return [(claim.post.id, claim.channel) for claim in claims]

    for tenant in ("acme", "studio"):
        found = [(f"{tenant}_po_1", "youtube"), (f"{tenant}_po_2", "youtube")]
        assert ids(store.identified(tenant, "youtube")) == found
    assert ids(store.orphaned("youtube")) == [("acme_po_1", "youtube"), ("acme_po_2", "youtube")]
    store.withdraw("studio", "youtube")
    assert len(store.orphaned("youtube")) == 4


def test_a_failed_post_is_told_to_the_one_who_connected_its_channel(store):
    assert store.contact("acme", "tiktok") is None
    store.connect(connection_of("acme", notify="meta@acme.example"), TOKEN)
    grant(store, "tiktok")
    assert store.contact("acme", "tiktok").notify == "team@acme.example"
    assert store.contact("acme", "facebook").notify == "meta@acme.example"
    # Its own connection is gone, so any other one has to do.
    store.withdraw("acme", "tiktok")
    assert store.contact("acme", "tiktok").notify == "meta@acme.example"


def test_another_token_key_does_not_open_the_accounts_from_the_browser(store, path):
    grant(store, "youtube")
    store.check_tokens()
    other = Store(path, Vault("another-key-of-at-least-32-characters"))
    with pytest.raises(RuntimeError, match="'acme' does not open. TOKEN_KEY is not the one"):
        other.check_tokens()
    other.close()


def test_the_same_token_is_sealed_differently_every_time():
    vault = Vault(TOKEN_KEY)
    assert vault.seal("acme", TOKEN) != vault.seal("acme", TOKEN)


def test_a_sealed_token_opens_for_its_own_tenant_only(store, path):
    store.connect(connection_of("acme"), TOKEN)
    store.connect(connection_of("studio"), "token-of-the-studio")
    database = sqlite3.connect(path)
    with database:
        database.execute(
            """UPDATE connections SET token =
            (SELECT token FROM connections WHERE tenant = 'acme') WHERE tenant = 'studio'"""
        )
    database.close()
    with pytest.raises(SealError, match="tenant 'studio' does not open"):
        store.token("studio")


@pytest.mark.parametrize("sealed", ["", "AAAA", "no base64!", "ä"])
def test_a_damaged_token_is_told_apart_from_a_crash(sealed):
    with pytest.raises(SealError):
        Vault(TOKEN_KEY).open("acme", sealed)


def test_another_token_key_stops_the_start_and_names_the_tenant(store, path):
    store.check_tokens()
    store.connect(connection_of("acme"), TOKEN)
    store.check_tokens()
    other = Store(path, Vault("another-key-of-at-least-32-characters"))
    with pytest.raises(RuntimeError, match="'acme' does not open. TOKEN_KEY is not the one"):
        other.check_tokens()
    other.close()


def test_the_service_sees_what_an_admin_command_changes(store, path):
    admin = Store(path, Vault(TOKEN_KEY))
    admin.connect(connection_of("acme"), TOKEN)
    admin.close()
    assert store.token("acme") == TOKEN


def test_the_schema_is_made_once(store, path):
    store.connect(connection_of("acme"), TOKEN)
    store.close()
    again = Store(path, Vault(TOKEN_KEY))
    assert again.connection("acme") == connection_of("acme")
    again.close()


def test_a_migration_that_fails_leaves_the_schema_as_it_was(store, path, monkeypatch):
    broken = (*MIGRATIONS, ("CREATE TABLE extra (id TEXT)", "CREATE TABLE posts (id TEXT)"))
    monkeypatch.setattr(store_module, "MIGRATIONS", broken)
    with pytest.raises(RuntimeError, match="cannot be opened: table posts already exists"):
        Store(path, Vault(TOKEN_KEY))
    monkeypatch.undo()
    again = Store(path, Vault(TOKEN_KEY))
    database = sqlite3.connect(path)
    assert database.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),)
    assert not database.execute("SELECT 1 FROM sqlite_master WHERE name = 'extra'").fetchall()
    database.close()
    again.close()


def test_a_post_of_the_first_version_has_none_of_the_newer_fields(path, monkeypatch):
    monkeypatch.setattr(store_module, "MIGRATIONS", MIGRATIONS[:1])
    Store(path, Vault(TOKEN_KEY)).close()
    monkeypatch.undo()
    database = sqlite3.connect(path)
    with database:
        database.execute("INSERT INTO posts VALUES ('po_1', 'acme', 'Text', 1, 2, 3)")
        database.execute("INSERT INTO post_media VALUES ('po_1', 1, 'source', ?, 4)", (KEPT,))
        database.execute(
            "INSERT INTO targets (post_id, channel, status) VALUES ('po_1', 'facebook', 'failed')"
        )
    database.close()
    store = Store(path, Vault(TOKEN_KEY))
    post = post_of(
        text="Text",
        publish_at=1,
        created_at=2,
        updated_at=3,
        media=(Medium("source", KEPT, 4),),
        targets=(Target("facebook", "failed"),),
    )
    assert store.post("acme", "po_1") == post
    assert store.incomplete() == []
    store.close()


def test_a_post_of_the_second_version_keeps_its_images_and_has_no_cover(path, monkeypatch):
    monkeypatch.setattr(store_module, "MIGRATIONS", MIGRATIONS[:2])
    Store(path, Vault(TOKEN_KEY)).close()
    monkeypatch.undo()
    database = sqlite3.connect(path)
    with database:
        database.execute(
            """INSERT INTO posts (id, tenant, text, publish_at, created_at, updated_at)
            VALUES ('po_1', 'acme', 'Text', 1, 2, 3)"""
        )
        database.executemany(
            """INSERT INTO post_media (post_id, position, source_url, url, expires_at, alt_text)
            VALUES ('po_1', ?, ?, ?, 4, ?)""",
            [(1, "one", KEPT, "A red card"), (2, "two", KEPT, "")],
        )
        database.execute(
            """INSERT INTO targets (post_id, channel, status, label_status)
            VALUES ('po_1', 'facebook', 'published', 'published')"""
        )
    database.close()
    store = Store(path, Vault(TOKEN_KEY))
    post = post_of(
        text="Text",
        publish_at=1,
        created_at=2,
        updated_at=3,
        media=(Medium("one", KEPT, 4, "A red card"), Medium("two", KEPT, 4)),
        targets=(Target("facebook", "published", label_status="published"),),
    )
    assert store.post("acme", "po_1") == post
    assert (post.video, post.cover) == (None, None)
    store.close()


def test_a_post_of_the_third_version_has_no_settings_for_single_channels(path, monkeypatch):
    monkeypatch.setattr(store_module, "MIGRATIONS", MIGRATIONS[:3])
    older = Store(path, Vault(TOKEN_KEY))
    older.connect(connection_of("acme"), TOKEN)
    older.close()
    monkeypatch.undo()
    database = sqlite3.connect(path)
    with database:
        database.execute(
            """INSERT INTO posts (id, tenant, text, publish_at, created_at, updated_at)
            VALUES ('po_1', 'acme', 'Text', 1, 2, 3)"""
        )
        database.execute(
            """INSERT INTO post_media (post_id, position, source_url, url, expires_at)
            VALUES ('po_1', 1, 'source', ?, 4)""",
            (KEPT,),
        )
        database.execute(
            "INSERT INTO targets (post_id, channel, status) VALUES ('po_1', 'facebook', 'failed')"
        )
    database.close()
    store = Store(path, Vault(TOKEN_KEY))
    post = store.post("acme", "po_1")
    assert (post.tiktok, post.youtube, post.media[0].jpeg_url) == (None, None, "")
    assert (store.token("acme"), store.grants("acme")) == (TOKEN, [])
    store.close()


def test_an_account_of_the_fourth_version_was_never_checked(path, monkeypatch):
    monkeypatch.setattr(store_module, "MIGRATIONS", MIGRATIONS[:4])
    older = Store(path, Vault(TOKEN_KEY))
    grant(older, "youtube")
    older.close()
    monkeypatch.undo()
    store = Store(path, Vault(TOKEN_KEY))
    (account,) = store.grants("acme")
    assert (account.connected_at, account.ended_at) == (NOW, None)
    assert store.unchecked("youtube", NOW) == [account]
    assert store.tokens("acme", "youtube") == TOKENS
    store.close()


def test_the_database_of_a_newer_service_stops_the_start(store, path):
    database = sqlite3.connect(path)
    database.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    database.close()
    with pytest.raises(RuntimeError, match="A newer service has used it"):
        Store(path, Vault(TOKEN_KEY))


def test_a_file_that_is_no_database_stops_the_start(path):
    path.parent.mkdir()
    path.write_text("This is no database, but a text that is long enough to be read as one.")
    with pytest.raises(RuntimeError, match="The database cannot be opened"):
        Store(path, Vault(TOKEN_KEY))


def test_scheduled_posts_count_once_however_many_channels_they_have(store):
    add_post(store, "po_1", "acme", instagram="scheduled", facebook="scheduled")
    add_post(store, "po_2", "acme", instagram="published", facebook="scheduled")
    add_post(store, "po_3", "acme", instagram="cancelled")
    add_post(store, "po_4", "studio", instagram="scheduled")
    assert store.scheduled_posts("acme") == 2


def pairs(claims):
    return [(claim.post.id, claim.channel) for claim in claims]


def test_a_post_comes_back_with_all_its_fields(store):
    post = post_of(
        media=(Medium("source", KEPT, NOW, "A red card"), Medium("other", KEPT, NOW)),
        ai_generated=True,
        collaborators=("partner", "guest"),
        place_id="42",
        first_comment="Read more",
    )
    store.add_post(post, NOW)
    assert store.post("acme", "po_1") == post
    plain = replace(post, ai_generated=False, collaborators=(), place_id="", first_comment="")
    assert store.replace_post(post, plain) is True
    assert store.post("acme", "po_1") == plain
    assert store.replace_post(post, plain) is False


def test_a_video_comes_back_with_its_length_its_size_and_its_cover(store):
    post = post_of(media=(VIDEO,), cover=COVER, first_comment="Read more")
    store.add_post(post, NOW)
    stored = store.post("acme", "po_1")
    assert stored == post
    assert (stored.video, stored.files) == (VIDEO, (VIDEO, COVER))
    (facebook, instagram) = store.claim_due(NOW)
    assert (facebook.parts, instagram.parts) == (("cover", "comment"), ("comment",))
    plain = replace(store.post("acme", "po_1"), cover=None)
    assert store.replace_post(store.post("acme", "po_1"), plain) is True
    assert store.post("acme", "po_1").files == (VIDEO,)


def test_settings_for_single_channels_come_back(store):
    post = post_of(
        channels=["tiktok", "youtube"],
        media=(VIDEO,),
        tiktok=TikTokOptions(duet=False, own_brand=True, cover_at=1.5),
        youtube=YouTubeOptions(title="Grüße", privacy="unlisted"),
    )
    store.add_post(post, NOW)
    assert store.post("acme", "po_1") == post
    plain = replace(post, youtube=None, targets=(Target("tiktok"),))
    assert store.replace_post(post, plain) is True
    assert store.post("acme", "po_1") == plain


@pytest.mark.parametrize(
    ("options", "parts"),
    [
        ({}, ("cover", "comment")),
        ({"privacy": "unlisted"}, ("cover", "comment")),
        ({"privacy": "private"}, ("cover",)),
        ({"made_for_kids": True}, ("cover",)),
    ],
)
def test_what_follows_a_post_depends_on_its_channel(store, options, parts):
    post = post_of(
        channels=["instagram", "facebook", "tiktok", "youtube", "linkedin"],
        media=(VIDEO,),
        cover=COVER,
        ai_generated=True,
        first_comment="Read more",
        youtube=YouTubeOptions(**options),
    )
    store.add_post(post, NOW)
    assert {claim.channel: claim.parts for claim in store.claim_due(NOW)} == {
        "instagram": ("comment",),
        "facebook": ("cover", "comment"),
        "tiktok": (),
        "youtube": parts,
        "linkedin": ("comment",),
    }


def test_a_video_needs_no_label_after_it_is_out(store):
    for number, media in ((1, (VIDEO,)), (2, post_of().media)):
        store.add_post(post_of(f"po_{number}", media=media, ai_generated=True, text="x"), NOW)
    assert {(claim.post.id, claim.channel): claim.parts for claim in store.claim_due(NOW)} == {
        ("po_1", "facebook"): (),
        ("po_1", "instagram"): (),
        ("po_2", "facebook"): ("label",),
        ("po_2", "instagram"): (),
    }


@pytest.mark.parametrize("part", ["label", "cover"])
def test_a_target_is_told_about_once_nothing_more_can_happen_to_it(store, part):
    store.add_post(post_of(channels=["facebook"]), NOW)
    (claim,) = store.claim_due(NOW)
    store.update_target(claim, NOW, status="published", **{f"{part}_status": "publishing"})
    assert pairs(store.incomplete()) == [("po_1", "facebook")]
    failed = {f"{part}_status": "failed", "comment_status": "publishing"}
    store.update_target(claim, NOW, **failed)
    assert pairs(store.incomplete()) == [("po_1", "facebook")]
    assert store.untold() == []
    store.update_target(claim, NOW, comment_status="published")
    assert store.incomplete() == []
    assert pairs(store.untold()) == [("po_1", "facebook")]
    store.update_target(claim, NOW, notified_at=NOW)
    assert store.untold() == []


def test_what_is_due_is_taken_once_and_in_order(store):
    store.add_post(post_of("po_1", publish_at=NOW), NOW)
    store.add_post(post_of("po_2", publish_at=NOW - 60, channels=["facebook"]), NOW)
    store.add_post(post_of("po_3", publish_at=NOW + 1), NOW)
    due = [("po_2", "facebook"), ("po_1", "facebook"), ("po_1", "instagram")]
    assert pairs(store.claim_due(NOW)) == due
    assert store.claim_due(NOW) == []
    assert {target.status for target in store.post("acme", "po_1").targets} == {"publishing"}
    assert store.post("acme", "po_1").updated_at == NOW
    assert store.post("acme", "po_3") == post_of("po_3", publish_at=NOW + 1)


def test_only_a_target_that_was_not_sent_is_put_back(store):
    store.add_post(post_of(), NOW)
    facebook, instagram = store.claim_due(NOW)
    store.update_target(facebook, NOW, committed_at=NOW)
    assert store.release() == 1
    assert pairs(store.in_doubt()) == [("po_1", "facebook")]
    assert pairs(store.claim_due(NOW + HOUR)) == [("po_1", "instagram")]


def test_a_feed_token_stays_until_it_is_rotated(store):
    first = store.feed_token("acme")
    assert len(first) >= 32
    assert store.feed_token("acme") == first
    assert store.feed_token("studio") != first
    rotated = store.feed_token("acme", rotate=True)
    assert rotated != first
    assert store.feed_token("acme") == rotated


def everything_about(store, tenant):
    store.connect(connection_of(tenant, page_name=tenant, notify=f"team@{tenant}.example"), TOKEN)
    grant(store, "youtube", tenant=tenant)
    store.new_link(tenant, "tiktok", f"team@{tenant}.example", NOW)
    store.feed_token(tenant)
    store.add_post(post_of(f"po_{tenant}", tenant=tenant, text=f"Only for {tenant}"), NOW)


def test_a_deleted_tenant_is_gone_from_the_files_as_well(store, path):
    def files_with(text):
        return [file.name for file in path.parent.iterdir() if text in file.read_bytes()]

    everything_about(store, "leaving")
    everything_about(store, "staying")
    service = Store(path, Vault(TOKEN_KEY))
    kept = service.posts("staying")
    assert set(store.rows_of("leaving").values()) == {1}

    store.delete_tenant("leaving")
    assert files_with(b"Only for leaving")
    store.compact()
    assert files_with(b"leaving") == []
    assert files_with(b"Only for staying") == [path.name]
    assert set(service.rows_of("leaving").values()) == {0}
    assert set(service.rows_of("staying").values()) == {1}
    assert (service.posts("staying"), service.token("staying")) == (kept, TOKEN)
    service.close()


def test_no_table_about_a_tenant_is_forgotten(store, path):
    db = sqlite3.connect(path)
    tables = [name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    columns = {
        table: [row[1] for row in db.execute(f"PRAGMA table_info({table})")] for table in tables
    }
    db.close()
    assert {table for table in tables if "tenant" in columns[table]} == set(OF_A_TENANT)
    assert {table for table in tables if "post_id" in columns[table]} == set(tables) - set(
        OF_A_TENANT
    )


@pytest.mark.parametrize("column", ["status", "label_status", "cover_status", "comment_status"])
def test_a_tenant_stays_while_one_of_its_posts_is_on_its_way(store, column):
    everything_about(store, "acme")
    claim = Claim(store.post("acme", "po_acme"), "facebook")
    store.update_target(claim, NOW, **({"status": "published"} | {column: "publishing"}))
    with pytest.raises(RuntimeError, match="A post of acme is being published, so nothing was"):
        store.delete_tenant("acme")
    assert set(store.rows_of("acme").values()) == {1}
    store.delete_tenant("studio")
    store.update_target(claim, NOW, **{column: "failed"})
    store.delete_tenant("acme")
    assert set(store.rows_of("acme").values()) == {0}


def test_it_is_said_when_the_files_could_not_be_written_anew(path, monkeypatch):
    monkeypatch.setattr(store_module, "BUSY_TIMEOUT_S", 0.05)
    opened = Store(path, Vault(TOKEN_KEY))
    add_post(opened, "po_1", "acme", facebook="scheduled")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM posts").fetchall()
    opened.delete_tenant("acme")
    with pytest.raises(RuntimeError, match="can still be read in the files of the database"):
        opened.compact()
    reader.close()
    opened.compact()
    opened.close()


def test_a_backup_is_one_file_that_opens_on_its_own(store, tmp_path):
    store.connect(connection_of("acme"), TOKEN)
    folder = tmp_path / "backup"
    folder.mkdir()
    target = folder / "publish.sqlite3"
    store.backup(target)
    assert list(folder.iterdir()) == [target]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    database = sqlite3.connect(target)
    assert database.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    database.close()
    copy = Store(target, Vault(TOKEN_KEY))
    assert copy.token("acme") == TOKEN
    copy.close()


def test_a_backup_replaces_an_older_one(store, tmp_path):
    target = tmp_path / "backup.sqlite3"
    store.backup(target)
    store.connect(connection_of("acme"), TOKEN)
    store.backup(target)
    copy = Store(target, Vault(TOKEN_KEY))
    assert copy.connection("acme") is not None
    copy.close()


@pytest.mark.parametrize("name", ["publish.sqlite3", "publish.sqlite3-wal", "publish.sqlite3-shm"])
def test_a_backup_never_replaces_the_database_itself(store, path, name):
    store.connect(connection_of("acme"), TOKEN)
    with pytest.raises(RuntimeError, match="is the database itself"):
        store.backup(path.parent / ".." / "data" / name)
    assert store.token("acme") == TOKEN


def test_a_backup_that_fails_says_so_and_keeps_the_older_one(store, tmp_path):
    with pytest.raises(RuntimeError, match="The backup cannot be written"):
        store.backup(tmp_path / "missing" / "backup.sqlite3")

    folder = tmp_path / "backup"
    folder.mkdir()
    target = folder / "publish.sqlite3"
    target.write_text("the older copy")
    store.close()
    with pytest.raises(RuntimeError, match="The backup cannot be written"):
        store.backup(target)
    assert list(folder.iterdir()) == [target]
    assert target.read_text() == "the older copy"

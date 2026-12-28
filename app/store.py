import fcntl
import json
import os
import secrets
import sqlite3
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TextIO

from app.channel import SignIn, TikTokOptions, Tokens, YouTubeOptions, first_line
from app.config import Settings
from app.crypto import SealError, Vault
from app.files import is_document
from app.times import DAY_S

DATABASE = "publish.sqlite3"
SIDE_FILES = ("", "-wal", "-shm")
LOCK_FILE = "publish.lock"
BUSY_TIMEOUT_S = 10.0
LINK_S = 7 * DAY_S

FACEBOOK = "facebook"
INSTAGRAM = "instagram"
TIKTOK = "tiktok"
YOUTUBE = "youtube"
LINKEDIN = "linkedin"
NAMES = {
    INSTAGRAM: "Instagram",
    FACEBOOK: "Facebook",
    TIKTOK: "TikTok",
    YOUTUBE: "YouTube",
    LINKEDIN: "LinkedIn",
}
CHANNELS = tuple(NAMES)
# These two have one connection, with one token. Every other channel is connected in the browser.
META = (INSTAGRAM, FACEBOOK)
# What a post decides for one channel alone, in a field with the name of the channel. A post has it
# exactly when it goes there.
OPTIONS = {TIKTOK: TikTokOptions, YOUTUBE: YouTubeOptions}

SCHEDULED = "scheduled"
PUBLISHING = "publishing"
PUBLISHED = "published"
FAILED = "failed"
UNKNOWN = "unknown"
CANCELLED = "cancelled"

LABEL = "label"
COVER = "cover"
COMMENT = "comment"
PARTS = (LABEL, COVER, COMMENT)

# The cover of a video lies in post_media as well, in front of the media, which start at 1.
COVER_POSITION = 0

# Every table that names a tenant. The others belong to a post and go with it.
OF_A_TENANT = ("connections", "grants", "links", "feeds", "posts")

# One entry per version of the schema. An entry that was released stays as it is; a change is a
# new entry.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE connections (
            tenant TEXT PRIMARY KEY,
            page_id TEXT NOT NULL,
            page_name TEXT NOT NULL,
            instagram_id TEXT,
            instagram_username TEXT,
            token TEXT NOT NULL,
            notify TEXT NOT NULL,
            connected_at BIGINT NOT NULL
        )""",
        """CREATE TABLE feeds (
            tenant TEXT PRIMARY KEY,
            token TEXT NOT NULL UNIQUE
        )""",
        """CREATE TABLE posts (
            id TEXT PRIMARY KEY,
            tenant TEXT NOT NULL,
            text TEXT NOT NULL,
            publish_at BIGINT NOT NULL,
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL
        )""",
        "CREATE INDEX posts_by_tenant ON posts (tenant, publish_at)",
        """CREATE TABLE post_media (
            post_id TEXT NOT NULL REFERENCES posts (id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            source_url TEXT NOT NULL,
            url TEXT NOT NULL,
            expires_at BIGINT NOT NULL,
            PRIMARY KEY (post_id, position)
        )""",
        """CREATE TABLE targets (
            post_id TEXT NOT NULL REFERENCES posts (id) ON DELETE CASCADE,
            channel TEXT NOT NULL,
            status TEXT NOT NULL,
            container_id TEXT,
            committed_at BIGINT,
            published_id TEXT,
            permalink TEXT,
            error TEXT,
            published_at BIGINT,
            notified_at BIGINT,
            PRIMARY KEY (post_id, channel)
        )""",
        "CREATE INDEX targets_by_status ON targets (status)",
    ),
    (
        "ALTER TABLE posts ADD COLUMN ai_generated INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE posts ADD COLUMN collaborators TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE posts ADD COLUMN place_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE posts ADD COLUMN first_comment TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE post_media ADD COLUMN alt_text TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE targets ADD COLUMN label_status TEXT",
        "ALTER TABLE targets ADD COLUMN label_error TEXT",
        "ALTER TABLE targets ADD COLUMN comment_status TEXT",
        "ALTER TABLE targets ADD COLUMN comment_committed_at BIGINT",
        "ALTER TABLE targets ADD COLUMN comment_error TEXT",
    ),
    (
        "ALTER TABLE post_media ADD COLUMN seconds DOUBLE PRECISION",
        "ALTER TABLE post_media ADD COLUMN width INTEGER",
        "ALTER TABLE post_media ADD COLUMN height INTEGER",
        "ALTER TABLE targets ADD COLUMN cover_status TEXT",
        "ALTER TABLE targets ADD COLUMN cover_error TEXT",
    ),
    (
        """CREATE TABLE grants (
            tenant TEXT NOT NULL,
            channel TEXT NOT NULL,
            account_id TEXT NOT NULL,
            name TEXT NOT NULL,
            access_token TEXT NOT NULL,
            access_until BIGINT NOT NULL,
            refresh_token TEXT,
            refresh_until BIGINT,
            notify TEXT NOT NULL,
            connected_at BIGINT NOT NULL,
            reminded_at BIGINT,
            PRIMARY KEY (tenant, channel)
        )""",
        """CREATE TABLE links (
            tenant TEXT NOT NULL,
            channel TEXT NOT NULL,
            state TEXT NOT NULL UNIQUE,
            notify TEXT NOT NULL,
            expires_at BIGINT NOT NULL,
            PRIMARY KEY (tenant, channel)
        )""",
        "ALTER TABLE posts ADD COLUMN options TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE post_media ADD COLUMN jpeg_url TEXT NOT NULL DEFAULT ''",
    ),
    (
        "ALTER TABLE grants ADD COLUMN checked_at BIGINT",
        "ALTER TABLE grants ADD COLUMN ended_at BIGINT",
    ),
)


@dataclass(frozen=True)
class Channel:
    channel: str
    id: str
    name: str


@dataclass(frozen=True)
class Connection:
    """The accounts at Meta one tenant publishes to. The token is not part of it: Store.token() is
    the only way to it."""

    tenant: str
    page_id: str
    page_name: str
    instagram_id: str | None
    instagram_username: str | None
    notify: str
    connected_at: int

    @property
    def channels(self) -> tuple[Channel, ...]:
        page = Channel(FACEBOOK, self.page_id, self.page_name)
        if self.instagram_id is None:
            return (page,)
        return (Channel(INSTAGRAM, self.instagram_id, self.instagram_username or ""), page)


@dataclass(frozen=True)
class Grant:
    """The account one tenant publishes to on a channel whose owner has agreed in the browser.
    until is when they have to agree again, if the platform tells that, and ended_at is when it
    turned out that the consent does not count any more. The tokens are not part of it:
    Store.tokens() is the only way to them."""

    tenant: str
    channel: str
    account_id: str
    name: str
    notify: str
    connected_at: int
    until: int | None
    ended_at: int | None = None

    @property
    def channels(self) -> tuple[Channel, ...]:
        return (Channel(self.channel, self.account_id, self.name),)

    @property
    def kept_until(self) -> int | None:
        """When an account whose consent has ended is deleted, unless its owner agrees again before.
        That is as long as the link works that they get."""
        return None if self.ended_at is None else self.ended_at + LINK_S


@dataclass(frozen=True)
class Link:
    """What the owner of an account opens to connect it to a tenant. state is its secret."""

    tenant: str
    channel: str
    state: str
    notify: str
    expires_at: int


@dataclass(frozen=True)
class Medium:
    """One picture of a post, its video or its PDF. source_url is the output it came as, url the
    copy that contentgun-assets keeps for the post until expires_at. jpeg_url is a second copy of a
    picture, for TikTok, which takes no PNG. Only a video has a length and a size."""

    source_url: str
    url: str
    expires_at: int
    alt_text: str = ""
    jpeg_url: str = ""
    seconds: float | None = None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class Target:
    """One channel of a post. committed_at is set right before the request that publishes: without
    it nothing can be out. container_id is what the platform can be asked for afterwards: the
    container on Instagram, the video on Facebook, and on TikTok and YouTube the id that comes with
    the answer to that request. The AI label, the cover and the comment are parts that are added to
    a post that is out, so before that they have no status. comment_committed_at is set right before
    the request that adds the comment."""

    channel: str
    status: str = SCHEDULED
    container_id: str | None = None
    committed_at: int | None = None
    published_id: str | None = None
    permalink: str | None = None
    error: str | None = None
    published_at: int | None = None
    notified_at: int | None = None
    label_status: str | None = None
    label_error: str | None = None
    cover_status: str | None = None
    cover_error: str | None = None
    comment_status: str | None = None
    comment_committed_at: int | None = None
    comment_error: str | None = None

    @property
    def owed(self) -> tuple[str, ...]:
        """The parts that are still to be added."""
        return tuple(part for part in PARTS if getattr(self, f"{part}_status") == PUBLISHING)


@dataclass(frozen=True)
class Post:
    id: str
    tenant: str
    text: str
    publish_at: int
    created_at: int
    updated_at: int
    media: tuple[Medium, ...]
    targets: tuple[Target, ...]
    ai_generated: bool = False
    collaborators: Sequence[str] = ()
    place_id: str = ""
    first_comment: str = ""
    cover: Medium | None = None
    tiktok: TikTokOptions | None = None
    youtube: YouTubeOptions | None = None

    @property
    def title(self) -> str:
        return first_line(self.text)

    @property
    def video(self) -> Medium | None:
        return next((medium for medium in self.media if medium.seconds is not None), None)

    @property
    def document(self) -> Medium | None:
        return next((medium for medium in self.media if is_document(medium.source_url)), None)

    @property
    def files(self) -> tuple[Medium, ...]:
        """Everything that is kept for the post."""
        return self.media if self.cover is None else (*self.media, self.cover)

    def target(self, channel: str) -> Target:
        return next(target for target in self.targets if target.channel == channel)

    def takes_comment(self, channel: str) -> bool:
        """Whether a comment can be added there once the post is out."""
        return self.youtube.takes_comments if channel == YOUTUBE else channel != TIKTOK


@dataclass(frozen=True)
class Claim:
    """One target of a post, to be worked on."""

    post: Post
    channel: str

    @property
    def target(self) -> Target:
        return self.post.target(self.channel)

    @property
    def parts(self) -> tuple[str, ...]:
        """What is added to the post once it is out. Every other channel takes the AI label and the
        cover with the post, and Facebook takes the label with a video."""
        post, parts = self.post, []
        if self.channel == FACEBOOK and post.ai_generated and post.video is None:
            parts.append(LABEL)
        if self.channel in (FACEBOOK, YOUTUBE) and post.cover is not None:
            parts.append(COVER)
        if post.first_comment and post.takes_comment(self.channel):
            parts.append(COMMENT)
        return tuple(parts)


class Store:
    """The state of the service in one SQLite file: connections with their sealed tokens, feeds,
    posts. The service and the admin commands open it side by side. Every call is synchronous, so
    nothing on the event loop can come between a check and a write."""

    def __init__(self, path: Path, vault: Vault):
        self.path = path
        self._vault = vault
        self._lock: TextIO | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(mode=0o600)
            self._db = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, isolation_level=None)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode = WAL")
            # NORMAL may lose the last commits in a power cut, and with them the marker that a
            # post is on its way.
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.execute("PRAGMA foreign_keys = ON")
            self._migrate()
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(f"{path}: The database cannot be opened: {exc}.") from None

    def close(self) -> None:
        self._db.close()
        if self._lock is not None:
            self._lock.close()

    def hold(self) -> None:
        """Makes this the only service on the database. A second one would take what the first is
        publishing for the leftovers of a crash, and publish it again."""
        self._lock = self.path.with_name(LOCK_FILE).open("w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError(
                f"{self.path}: Another service uses this database. Run one process only."
            ) from None

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        if self._db.in_transaction:
            yield
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def _version(self) -> int:
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    def _migrate(self) -> None:
        if self._version() == len(MIGRATIONS):
            return
        with self._transaction():
            # Read again under the lock: an admin command may have migrated in between.
            version = self._version()
            if version > len(MIGRATIONS):
                raise RuntimeError(
                    f"{self.path}: The database has version {version} of the schema, and this "
                    f"service knows {len(MIGRATIONS)}. A newer service has used it."
                )
            for number, statements in enumerate(MIGRATIONS[version:], start=version + 1):
                for statement in statements:
                    self._db.execute(statement)
                self._db.execute(f"PRAGMA user_version = {number}")

    def connect(self, connection: Connection, token: str) -> None:
        """Stores the connection of a tenant in place of the one it had."""
        sealed = self._vault.seal(connection.tenant, token)
        with self._transaction():
            self._db.execute(
                """INSERT INTO connections (
                    tenant, page_id, page_name, instagram_id, instagram_username, token, notify,
                    connected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant) DO UPDATE SET
                    page_id = excluded.page_id,
                    page_name = excluded.page_name,
                    instagram_id = excluded.instagram_id,
                    instagram_username = excluded.instagram_username,
                    token = excluded.token,
                    notify = excluded.notify,
                    connected_at = excluded.connected_at""",
                (
                    connection.tenant,
                    connection.page_id,
                    connection.page_name,
                    connection.instagram_id,
                    connection.instagram_username,
                    sealed,
                    connection.notify,
                    connection.connected_at,
                ),
            )

    def disconnect(self, tenant: str) -> bool:
        """Deletes the connection of a tenant to Meta and its token. False if there was none."""
        with self._transaction():
            deleted = self._db.execute("DELETE FROM connections WHERE tenant = ?", (tenant,))
        return deleted.rowcount > 0

    def new_link(self, tenant: str, channel: str, notify: str, now: int) -> Link:
        """A link in place of the one before it, which leads nowhere from then on."""
        link = Link(tenant, channel, secrets.token_urlsafe(24), notify, now + LINK_S)
        with self._transaction():
            self._delete_of("links", tenant, channel)
            self._db.execute(
                "INSERT INTO links (tenant, channel, state, notify, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (tenant, channel, link.state, notify, link.expires_at),
            )
        return link

    def link(self, state: str) -> Link | None:
        row = self._db.execute("SELECT * FROM links WHERE state = ?", (state,)).fetchone()
        return None if row is None else _row_as(Link, row)

    def grant(self, link: Link, account: SignIn, now: int) -> bool:
        """Stores the account that a link has brought, in place of the one the tenant had there. A
        link works once: False if it is used up or replaced."""
        with self._transaction():
            if self.link(link.state) is None:
                return False
            self._delete_of("links", link.tenant, link.channel)
            self._delete_of("grants", link.tenant, link.channel)
            self._db.execute(
                """INSERT INTO grants (
                    tenant, channel, account_id, name, notify, connected_at, access_token,
                    access_until, refresh_token, refresh_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    link.tenant,
                    link.channel,
                    account.account_id,
                    account.name,
                    link.notify,
                    now,
                    *self._sealed(link.tenant, account.tokens),
                ),
            )
        return True

    def withdraw(self, tenant: str, channel: str) -> bool:
        """Deletes the account of a tenant on a channel other than those of Meta, and its tokens.
        False if there was none."""
        with self._transaction():
            return self._delete_of("grants", tenant, channel)

    def _delete_of(self, table: str, tenant: str, channel: str) -> bool:
        deleted = self._db.execute(
            f"DELETE FROM {table} WHERE tenant = ? AND channel = ?", (tenant, channel)
        )
        return deleted.rowcount > 0

    def grants(self, tenant: str) -> list[Grant]:
        return self._grants("tenant = ?", tenant)

    def ending(self, before: int, connected_before: int) -> list[Grant]:
        """The accounts whose owner has to agree again before a time, or already now because the
        consent has ended, and was not reminded of it yet."""
        return self._grants(
            "(until <= ? OR ended_at IS NOT NULL) AND connected_at <= ? AND reminded_at IS NULL",
            before,
            connected_before,
        )

    def unchecked(self, channel: str, before: int) -> list[Grant]:
        """The accounts on a channel that were neither connected nor checked after a time."""
        return self._grants(
            "channel = ? AND COALESCE(checked_at, connected_at) <= ?", channel, before
        )

    def lapsed(self, now: int) -> list[Grant]:
        """The accounts whose consent has ended, and whose owner did not agree again in time."""
        return [grant for grant in self._grants("ended_at IS NOT NULL") if grant.kept_until <= now]

    def update_grant(self, grant: Grant, **values: object) -> bool:
        """Sets columns of an account. False if it was disconnected or connected again since."""
        columns = ", ".join(f"{name} = ?" for name in values)
        with self._transaction():
            updated = self._db.execute(
                f"""UPDATE grants SET {columns}
                WHERE tenant = ? AND channel = ? AND connected_at = ?""",
                (*values.values(), grant.tenant, grant.channel, grant.connected_at),
            )
        return updated.rowcount > 0

    def _grants(self, condition: str, *values: object) -> list[Grant]:
        rows = self._db.execute(
            f"""SELECT * FROM (
                SELECT *, CASE WHEN refresh_token IS NULL THEN access_until ELSE refresh_until END
                AS until FROM grants
            ) AS ends WHERE {condition}""",
            values,
        ).fetchall()
        grants = [_row_as(Grant, row) for row in rows]
        return sorted(grants, key=lambda grant: (grant.tenant, CHANNELS.index(grant.channel)))

    def tokens(self, tenant: str, channel: str) -> Tokens | None:
        row = self._db.execute(
            "SELECT * FROM grants WHERE tenant = ? AND channel = ?", (tenant, channel)
        ).fetchone()
        if row is None:
            return None
        refresh = row["refresh_token"]
        return Tokens(
            self._vault.open(tenant, row["access_token"]),
            row["access_until"],
            None if refresh is None else self._vault.open(tenant, refresh),
            row["refresh_until"],
        )

    def renew(self, tenant: str, channel: str, before: Tokens, after: Tokens) -> None:
        """Stores the tokens that have replaced others, unless the account was disconnected or
        connected again in the meantime."""
        with self._transaction():
            if self.tokens(tenant, channel) != before:
                return
            self._db.execute(
                """UPDATE grants SET access_token = ?, access_until = ?, refresh_token = ?,
                refresh_until = ? WHERE tenant = ? AND channel = ?""",
                (*self._sealed(tenant, after), tenant, channel),
            )

    def _sealed(self, tenant: str, tokens: Tokens) -> tuple[str, int, str | None, int | None]:
        refresh = tokens.refresh
        return (
            self._vault.seal(tenant, tokens.access),
            tokens.access_until,
            None if refresh is None else self._vault.seal(tenant, refresh),
            tokens.refresh_until,
        )

    def connection(self, tenant: str) -> Connection | None:
        row = self._db.execute("SELECT * FROM connections WHERE tenant = ?", (tenant,)).fetchone()
        return None if row is None else _row_as(Connection, row)

    def connections(self, tenant: str) -> list[Connection | Grant]:
        """Everything a tenant is connected to."""
        connection = self.connection(tenant)
        return [*([] if connection is None else [connection]), *self.grants(tenant)]

    def connected(self) -> list[str]:
        """The tenants that are connected to anything."""
        rows = self._db.execute(
            "SELECT tenant FROM connections UNION SELECT tenant FROM grants ORDER BY tenant"
        ).fetchall()
        return [row["tenant"] for row in rows]

    def channels(self, tenant: str) -> list[Channel]:
        """Every account a tenant publishes to."""
        return [
            channel for connection in self.connections(tenant) for channel in connection.channels
        ]

    def contact(self, tenant: str, channel: str) -> Connection | Grant | None:
        """The connection whose owner is told about a post on a channel. Once the channel is
        disconnected, any other one of the tenant."""
        connections = self.connections(tenant)
        for connection in connections:
            if channel in [account.channel for account in connection.channels]:
                return connection
        return connections[0] if connections else None

    def token(self, tenant: str) -> str | None:
        row = self._db.execute(
            "SELECT token FROM connections WHERE tenant = ?", (tenant,)
        ).fetchone()
        return None if row is None else self._vault.open(tenant, row["token"])

    def check_tokens(self) -> None:
        """Every stored token opens with the TOKEN_KEY of the service, or the start stops: a wrong
        key would otherwise show when the first scheduled post fails."""
        for tenant in self.connected():
            try:
                self.token(tenant)
                for grant in self.grants(tenant):
                    self.tokens(tenant, grant.channel)
            except SealError as exc:
                raise RuntimeError(
                    f"{exc} TOKEN_KEY is not the one it was stored with. Set that one, or "
                    "connect the tenant again."
                ) from None

    def scheduled_posts(self, tenant: str, channels: Sequence[str] = CHANNELS) -> int:
        """How many posts wait for their time on at least one of these channels."""
        row = self._db.execute(
            f"""SELECT COUNT(DISTINCT posts.id) AS waiting
            FROM posts JOIN targets ON targets.post_id = posts.id
            WHERE posts.tenant = ? AND targets.status = 'scheduled'
            AND targets.channel IN ({", ".join("?" * len(channels))})""",
            (tenant, *channels),
        ).fetchone()
        return row["waiting"]

    def feed_token(self, tenant: str, *, rotate: bool = False) -> str:
        """The secret part of the calendar URL of a tenant, made when it is first asked for."""
        with self._transaction():
            row = self._db.execute("SELECT token FROM feeds WHERE tenant = ?", (tenant,)).fetchone()
            if row is not None and not rotate:
                return row["token"]
            token = secrets.token_urlsafe(24)
            self._db.execute(
                """INSERT INTO feeds (tenant, token) VALUES (?, ?)
                ON CONFLICT (tenant) DO UPDATE SET token = excluded.token""",
                (tenant, token),
            )
        return token

    def tenant_of_feed(self, token: str) -> str | None:
        row = self._db.execute("SELECT tenant FROM feeds WHERE token = ?", (token,)).fetchone()
        return None if row is None else row["tenant"]

    def add_post(self, post: Post, same_since: int) -> str | None:
        """Stores a new post, unless it would double one that the tenant has created after
        same_since. Then the id of that one comes back."""
        with self._transaction():
            for other in self._posts(
                "tenant = ? AND text = ? AND created_at > ?", post.tenant, post.text, same_since
            ):
                if _doubles(post, other):
                    return other.id
            self._insert(post)
        return None

    def replace_post(self, before: Post, after: Post) -> bool:
        """Stores after in place of before. False if before is no longer what is stored."""
        with self._transaction():
            if self._posts("id = ?", before.id) != [before]:
                return False
            # ON DELETE CASCADE takes its media and targets along.
            self._db.execute("DELETE FROM posts WHERE id = ?", (before.id,))
            self._insert(after)
        return True

    def _insert(self, post: Post) -> None:
        options = {name: getattr(post, name) for name in OPTIONS}
        self._db.execute(
            """INSERT INTO posts (
                id, tenant, text, publish_at, created_at, updated_at, ai_generated, collaborators,
                place_id, first_comment, options
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                post.id,
                post.tenant,
                post.text,
                post.publish_at,
                post.created_at,
                post.updated_at,
                int(post.ai_generated),
                " ".join(post.collaborators),
                post.place_id,
                post.first_comment,
                json.dumps(
                    {name: asdict(given) for name, given in options.items() if given is not None}
                ),
            ),
        )
        cover = [] if post.cover is None else [(COVER_POSITION, post.cover)]
        self._db.executemany(
            """INSERT INTO post_media (
                post_id, position, source_url, url, expires_at, alt_text, jpeg_url, seconds, width,
                height
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    post.id,
                    position,
                    medium.source_url,
                    medium.url,
                    medium.expires_at,
                    medium.alt_text,
                    medium.jpeg_url,
                    medium.seconds,
                    medium.width,
                    medium.height,
                )
                for position, medium in (*cover, *enumerate(post.media, start=1))
            ],
        )
        self._db.executemany(
            "INSERT INTO targets (post_id, channel, status) VALUES (?, ?, ?)",
            [(post.id, target.channel, target.status) for target in post.targets],
        )

    def post(self, tenant: str, post_id: str) -> Post | None:
        posts = self._posts("tenant = ? AND id = ?", tenant, post_id)
        return posts[0] if posts else None

    def posts(
        self,
        tenant: str,
        *,
        since: int | None = None,
        until: int | None = None,
        status: str | None = None,
    ) -> list[Post]:
        """The posts of a tenant by the time they are due, from since up to but not including
        until, and with a status those that have it on at least one channel."""
        conditions, values = ["tenant = ?"], [tenant]
        if since is not None:
            conditions.append("publish_at >= ?")
            values.append(since)
        if until is not None:
            conditions.append("publish_at < ?")
            values.append(until)
        if status is not None:
            conditions.append(
                """EXISTS (SELECT 1 FROM targets
                WHERE targets.post_id = posts.id AND targets.status = ?)"""
            )
            values.append(status)
        return self._posts(" AND ".join(conditions), *values)

    def _posts(self, condition: str, *values: object) -> list[Post]:
        """The posts that meet a condition on their table, with their media and targets."""
        chosen = f"SELECT id FROM posts WHERE {condition}"
        media, covers, targets = defaultdict(list), {}, defaultdict(list)
        for row in self._db.execute(
            f"SELECT * FROM post_media WHERE post_id IN ({chosen}) ORDER BY position", values
        ):
            medium = _row_as(Medium, row)
            if row["position"] == COVER_POSITION:
                covers[row["post_id"]] = medium
            else:
                media[row["post_id"]].append(medium)
        for row in self._db.execute(f"SELECT * FROM targets WHERE post_id IN ({chosen})", values):
            targets[row["post_id"]].append(_row_as(Target, row))
        rows = self._db.execute(
            f"SELECT * FROM posts WHERE {condition} ORDER BY publish_at, created_at, id", values
        ).fetchall()
        return [
            Post(
                **{name: row[name] for name in row.keys() if name != "options"}
                | {
                    "ai_generated": bool(row["ai_generated"]),
                    "collaborators": tuple(row["collaborators"].split()),
                }
                | {
                    name: OPTIONS[name](**given)
                    for name, given in json.loads(row["options"]).items()
                },
                media=tuple(media[row["id"]]),
                cover=covers.get(row["id"]),
                targets=tuple(
                    sorted(targets[row["id"]], key=lambda target: CHANNELS.index(target.channel))
                ),
            )
            for row in rows
        ]

    def claim_due(self, now: int) -> list[Claim]:
        """The scheduled targets whose time has come. They are set to publishing on the way, so
        that nobody takes one twice."""
        with self._transaction():
            due = self._claims("targets.status = 'scheduled' AND posts.publish_at <= ?", now)
            for claim in due:
                self.update_target(claim, now, status=PUBLISHING)
        return due

    def release(self) -> int:
        """Puts the targets back that were taken, but not sent, before the service stopped."""
        with self._transaction():
            released = self._db.execute(
                """UPDATE targets SET status = 'scheduled'
                WHERE status = 'publishing' AND committed_at IS NULL"""
            )
        return released.rowcount

    def in_doubt(self) -> list[Claim]:
        """The targets that were sent, but whose outcome was not stored before the service
        stopped."""
        return self._claims("targets.status = 'publishing' AND targets.committed_at IS NOT NULL")

    def incomplete(self) -> list[Claim]:
        """The targets that are out, but were not given all their parts before the service
        stopped."""
        return self._claims(
            """targets.label_status = 'publishing' OR targets.cover_status = 'publishing'
            OR targets.comment_status = 'publishing'"""
        )

    def untold(self) -> list[Claim]:
        """The targets that did not work out, or not in full, and that nobody was told about. One
        that still waits for its comment may have more to tell."""
        return self._claims(
            """targets.notified_at IS NULL AND (
                targets.status IN ('failed', 'unknown')
                OR targets.comment_status IN ('failed', 'unknown')
                OR (
                    (
                        targets.label_status IN ('failed', 'unknown')
                        OR targets.cover_status IN ('failed', 'unknown')
                    )
                    AND COALESCE(targets.comment_status, '') <> 'publishing'
                )
            )"""
        )

    def identified(self, tenant: str, channel: str) -> list[Claim]:
        """The targets of a tenant on a channel that hold an id of its platform, as far as nothing
        is left to do for them."""
        return self._identified(channel, "posts.tenant = ?", tenant)

    def orphaned(self, channel: str) -> list[Claim]:
        """The same for all tenants that are not connected to the channel any more."""
        return self._identified(
            channel, "posts.tenant NOT IN (SELECT tenant FROM grants WHERE channel = ?)", channel
        )

    def _identified(self, channel: str, condition: str, *values: object) -> list[Claim]:
        claims = self._claims(
            f"targets.channel = ? AND targets.container_id IS NOT NULL AND {condition}",
            channel,
            *values,
        )
        return [
            claim for claim in claims if claim.target.status != PUBLISHING and not claim.target.owed
        ]

    def reread(self, claim: Claim) -> Claim:
        return Claim(self._posts("id = ?", claim.post.id)[0], claim.channel)

    def _claims(self, condition: str, *values: object) -> list[Claim]:
        rows = self._db.execute(
            f"""SELECT targets.post_id, targets.channel
            FROM targets JOIN posts ON posts.id = targets.post_id
            WHERE {condition} ORDER BY posts.publish_at, posts.id, targets.channel""",
            values,
        ).fetchall()
        posts = {post_id: self._posts("id = ?", post_id)[0] for post_id, _ in rows}
        return [Claim(posts[post_id], channel) for post_id, channel in rows]

    def update_target(self, claim: Claim, now: int, **values: object) -> None:
        """Sets columns of one target and marks its post as changed."""
        columns = ", ".join(f"{name} = ?" for name in values)
        with self._transaction():
            self._db.execute(
                f"UPDATE targets SET {columns} WHERE post_id = ? AND channel = ?",
                (*values.values(), claim.post.id, claim.channel),
            )
            self._db.execute("UPDATE posts SET updated_at = ? WHERE id = ?", (now, claim.post.id))

    def rows_of(self, tenant: str) -> dict[str, int]:
        """How much is stored about a tenant, by table."""
        return {
            table: self._db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE tenant = ?", (tenant,)
            ).fetchone()[0]
            for table in OF_A_TENANT
        }

    def delete_tenant(self, tenant: str) -> None:
        """Deletes everything about a tenant, unless one of its posts is on its way: the scheduler
        still has to store what becomes of that one."""
        with self._transaction():
            if self._claims(
                """posts.tenant = ? AND 'publishing' IN (
                    targets.status, targets.label_status, targets.cover_status,
                    targets.comment_status
                )""",
                tenant,
            ):
                raise RuntimeError(
                    f"A post of {tenant} is being published, so nothing was deleted. Try again "
                    "once it is out. A video can take half an hour."
                )
            for table in OF_A_TENANT:
                self._db.execute(f"DELETE FROM {table} WHERE tenant = ?", (tenant,))

    def compact(self) -> None:
        """Writes the files of the database anew. Until then, what was deleted can be read in
        them."""
        try:
            self._db.execute("VACUUM")
            busy = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            if busy:
                raise sqlite3.OperationalError("database is locked")
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"{self.path}: What was deleted can still be read in the files of the database: "
                f"{exc}."
            ) from None

    def backup(self, target: Path) -> None:
        """Copies the database into a file of its own while the service writes to it. An older
        copy is replaced only once the new one is complete."""
        live = {self.path.with_name(f"{self.path.name}{suffix}").resolve() for suffix in SIDE_FILES}
        if target.resolve() in live:
            raise RuntimeError(f"{target} is the database itself. Name another file.")
        try:
            with tempfile.TemporaryDirectory(dir=target.parent, prefix=".backup-") as folder:
                copy = Path(folder) / DATABASE
                self._db.execute("VACUUM INTO ?", (str(copy),))
                copy.chmod(0o600)
                os.replace(copy, target)
        except (OSError, sqlite3.Error) as exc:
            raise RuntimeError(f"{target}: The backup cannot be written: {exc}.") from None


def platform(channel: str) -> str:
    """Who answers for a channel, as an error calls it."""
    return "Meta" if channel in META else NAMES[channel]


def _row_as(kind: type, row: sqlite3.Row):
    return kind(**{name: row[name] for name in kind.__dataclass_fields__})


def _doubles(post: Post, other: Post) -> bool:
    """Whether a post with the same text would show the same media on one channel twice. What failed
    or was cancelled shows nothing."""
    shown = {target.channel for target in other.targets if target.status not in (FAILED, CANCELLED)}
    return any(target.channel in shown for target in post.targets) and (
        [medium.source_url for medium in post.media]
        == [medium.source_url for medium in other.media]
    )


def open_store(config: Settings) -> Store:
    return Store(config.data_dir / DATABASE, Vault(config.token_key))

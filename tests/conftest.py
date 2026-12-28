import os

API_KEY = "test-key-of-the-suite"
INTERNAL_KEY = "internal-key-of-the-test-suite-0123456789"
TOKEN_KEY = "token-key-of-the-test-suite-0123456789"
KEEP_KEY = "keep-key-of-the-test-suite"

# Assigned, not setdefault: an exported variable in the developer's shell or a line in .env
# must not silently change what the suite is testing. A blank value counts as unset.
os.environ["API_KEYS"] = API_KEY
os.environ["TENANTS_FILE"] = ""
os.environ["INTERNAL_KEY"] = ""
os.environ["TOKEN_KEY"] = TOKEN_KEY
os.environ["PUBLIC_FILES_URL"] = "https://files.example"
os.environ["ASSETS_BASE_URL"] = "http://assets.example"
os.environ["ASSETS_KEEP_KEY"] = KEEP_KEY
os.environ["GRAPH_API_VERSION"] = "v27.0"
os.environ["MAIL"] = "console"
os.environ["LOG_FORMAT"] = "text"
for name in (
    "LATE_TOLERANCE_MINUTES",
    "MAX_SCHEDULE_DAYS",
    "PUBLIC_API_URL",
    "TIKTOK_CLIENT_ID",
    "TIKTOK_CLIENT_SECRET",
    "YOUTUBE_CLIENT_ID",
    "YOUTUBE_CLIENT_SECRET",
    "LINKEDIN_CLIENT_ID",
    "LINKEDIN_CLIENT_SECRET",
    "LINKEDIN_API_VERSION",
    "MAIL_FROM",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_SECURITY",
    "SMTP_USER",
    "SMTP_PASSWORD",
):
    os.environ[name] = ""

import asyncio  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402
from collections.abc import AsyncIterator, Iterator, Sequence  # noqa: E402
from contextlib import asynccontextmanager, contextmanager  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from asgi_lifespan import LifespanManager  # noqa: E402

from app import assets, linkedin, meta, tiktok, youtube  # noqa: E402
from app import channel as channels  # noqa: E402
from app.channel import SignIn, Tokens  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.notify import Notifier  # noqa: E402
from app.store import (  # noqa: E402
    OPTIONS,
    Claim,
    Connection,
    Link,
    Medium,
    Post,
    Store,
    Target,
    open_store,
)
from app.times import Clock  # noqa: E402
from tests.fake_assets import FakeAssets  # noqa: E402
from tests.fake_graph import INSTAGRAM_ID, PAGE_ID, TOKEN, FakeGraph  # noqa: E402
from tests.fake_linkedin import MEMBER_ID, FakeLinkedIn  # noqa: E402
from tests.fake_platform import FakeStorage  # noqa: E402
from tests.fake_tiktok import OPEN_ID, FakeTikTok  # noqa: E402
from tests.fake_youtube import CHANNEL_ID, FakeYouTube  # noqa: E402

NOW = 1_798_100_000
HOUR = 3600
DAY = 24 * HOUR
TEXT = "First line of the caption\n\nAnd the rest"
KEPT = "https://files.example/p/acme/kept/card.png"
UNTIL = NOW + 7 * DAY
VIDEO = Medium(
    "https://files.example/o/acme/1/video_1a2b3c4d.mp4",
    "https://files.example/p/acme/kept/video_1a2b3c4d.mp4",
    UNTIL,
    seconds=42.5,
    width=1080,
    height=1920,
)
COVER = Medium("https://files.example/o/acme/2/cover.png", KEPT, UNTIL)
APPS = {
    "public_api_url": "https://api.example",
    "tiktok_client_id": "id-of-the-app-at-tiktok",
    "tiktok_client_secret": "secret-of-the-app-at-tiktok",
    "youtube_client_id": "id-of-the-app-at-youtube",
    "youtube_client_secret": "secret-of-the-app-at-youtube",
    "linkedin_client_id": "id-of-the-app-at-linkedin",
    "linkedin_client_secret": "secret-of-the-app-at-linkedin",
}
ACCOUNTS = {
    "tiktok": (OPEN_ID, "acme"),
    "youtube": (CHANNEL_ID, "Acme Films"),
    "linkedin": (MEMBER_ID, "Ada Acme"),
}


def key_hash(key: str) -> str:
    return f"sha256:{hashlib.sha256(key.encode('utf-8')).hexdigest()}"


def write_tenants_file(path: Path, tenants: dict[str, dict[str, Any]]) -> Path:
    """A tenants file with one table per tenant. JSON values are valid TOML values."""
    lines = []
    for name, table in tenants.items():
        lines.append(f"[tenants.{json.dumps(name)}]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in table.items())
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def settings_for(tmp_path: Path, **changes: Any) -> Settings:
    values: dict[str, Any] = {"data_dir": tmp_path / "data"}
    return Settings(**(values | changes))


def connection_of(tenant: str, **changes: Any) -> Connection:
    values = {
        "page_id": PAGE_ID,
        "page_name": "Acme GmbH",
        "instagram_id": INSTAGRAM_ID,
        "instagram_username": "acme",
        "notify": "team@acme.example",
        "connected_at": 1_766_500_000,
    }
    return Connection(tenant=tenant, **(values | changes))


class FakeClock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


@contextmanager
def stored(config: Settings) -> Iterator[Store]:
    """The database of a service, as an admin command opens it."""
    store = open_store(config)
    try:
        yield store
    finally:
        store.close()


def connect(config: Settings, tenant: str, **changes: Any) -> None:
    with stored(config) as store:
        store.connect(connection_of(tenant, **changes), TOKEN)


def agree(
    config: Settings, channel: str, *, tenant: str = "acme", at: int = NOW, **tokens: Any
) -> None:
    """Connects the account of a tenant the way its owner does it in the browser."""
    values = {
        "access": "access-token-of-the-test-suite",
        "access_until": at + 60 * DAY,
        "refresh": None if channel == "linkedin" else "refresh-token-of-the-test-suite",
    }
    account = SignIn(*ACCOUNTS[channel], Tokens(**(values | tokens)))
    with stored(config) as store:
        link = store.new_link(tenant, channel, "team@acme.example", at)
        assert store.grant(link, account, at)


def post_of(
    post_id: str = "po_1",
    *,
    channels: Sequence[str] = ("instagram", "facebook"),
    slides: int = 1,
    **changes: Any,
) -> Post:
    """A post that an hour ago was planned for now."""
    values = {
        "tenant": "acme",
        "text": TEXT,
        "publish_at": NOW,
        "created_at": NOW - HOUR,
        "updated_at": NOW - HOUR,
        "media": tuple(
            Medium(f"https://files.example/o/acme/{number}/card.png", KEPT, UNTIL)
            for number in range(slides)
        ),
        "targets": tuple(Target(channel) for channel in channels),
    } | {channel: kind() for channel, kind in OPTIONS.items() if channel in channels}
    return Post(id=post_id, **(values | changes))


def store_post(config: Settings, post: Post, **states: dict[str, Any]) -> None:
    """Stores a post the way an earlier run left it: for each channel the columns that differ from
    those of a new post."""
    with stored(config) as store:
        assert store.add_post(post, NOW) is None
        for channel, columns in states.items():
            store.update_target(Claim(post, channel), post.updated_at, **columns)


def bearer(key: str, tenant: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {key}"}
    return headers if tenant is None else headers | {"X-Contentgun-Tenant": tenant}


async def settled(client: httpx.AsyncClient) -> None:
    """Waits until the scheduler has done all it has taken."""
    scheduler = client.app.state.scheduler
    while scheduler.tasks:
        await asyncio.wait(scheduler.tasks)


@asynccontextmanager
async def running(config: Settings, clock: Clock = time.time) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(config, clock=clock)
    async with LifespanManager(app) as manager:
        transport = httpx.ASGITransport(app=manager.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            client.app = app
            yield client


async def ticks(config: Settings, clock: FakeClock, *moments: int) -> None:
    """Lets the scheduler of one run of the service look at these moments after NOW."""
    async with running(config, clock) as client:
        for moment in moments:
            clock.now = NOW + moment
            client.app.state.scheduler.tick()
            await settled(client)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def refuse(self, request):
        raise AssertionError(f"The test asked the network for {request.url.host}.")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


@pytest.fixture
def no_delays(monkeypatch):
    for module in (meta, tiktok, youtube, linkedin):
        for name in [name for name in vars(module) if name.endswith("_DELAYS_S")]:
            monkeypatch.setattr(module, name, (0.0,) * len(getattr(module, name)))
    monkeypatch.setattr(linkedin, "PAUSE_S", 0.0)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def config(tmp_path):
    path = write_tenants_file(
        tmp_path / "tenants.toml",
        {
            "acme": {"api_keys": [key_hash("acme-key")], "publish": True},
            "quiet": {"api_keys": [key_hash("quiet-key")]},
            "studio": {"api_keys": [key_hash("studio-key")], "publish": True},
        },
    )
    return settings_for(tmp_path, api_keys="", tenants_file=path, internal_key=INTERNAL_KEY)


@pytest.fixture
def with_apps(config):
    """The settings of a service with an app at every platform that wants one."""
    return config.model_copy(update=APPS)


@pytest.fixture
def fake_assets(monkeypatch):
    """The contentgun-assets that every client made during the test talks to."""
    service = FakeAssets()
    new_client = assets.new_client
    monkeypatch.setattr(
        assets, "new_client", lambda config: new_client(config, httpx.MockTransport(service))
    )
    return service


@pytest.fixture
def fake(monkeypatch):
    """The Graph API that every client made during the test talks to."""
    graph_api = FakeGraph()
    new_client = meta.new_client
    monkeypatch.setattr(meta, "new_client", lambda: new_client(httpx.MockTransport(graph_api)))
    return graph_api


class Reminders:
    """The mails that ask for a consent, in place of sending them."""

    def __init__(self) -> None:
        self.links: list[tuple[str, str, str, Link]] = []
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


class Platforms:
    """The platforms whose accounts are connected in the browser, and the storage that their files
    come from, each under its hosts."""

    def __init__(self) -> None:
        self.storage = FakeStorage()
        self.tiktok = FakeTikTok()
        self.youtube = FakeYouTube()
        self.linkedin = FakeLinkedIn()
        self._hosts = {
            "files.example": self.storage,
            "business-api.tiktok.com": self.tiktok,
            "www.googleapis.com": self.youtube,
            "oauth2.googleapis.com": self.youtube,
            "api.linkedin.com": self.linkedin,
            "www.linkedin.com": self.linkedin,
        }

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        return await self._hosts[request.url.host](request)


@pytest.fixture
def platforms(monkeypatch):
    """What every client for these platforms that is made during the test talks to."""
    fakes = Platforms()
    new_client = channels.new_client
    monkeypatch.setattr(channels, "new_client", lambda: new_client(httpx.MockTransport(fakes)))
    return fakes

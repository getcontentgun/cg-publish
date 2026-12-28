import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__, assets, channel, meta
from app.accounts import Accounts, open_apps
from app.config import Settings, check, settings
from app.consents import Consents
from app.errors import register_exception_handlers
from app.logs import configure_logging
from app.notify import Notifier
from app.posts import Posts
from app.request_id import RequestIdMiddleware
from app.routers import channels, connect, feed, health, posts
from app.scheduler import Scheduler
from app.store import open_store
from app.tenants import Tenants, open_tenants
from app.times import Clock

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    config: Settings = app.state.settings
    clock: Clock = app.state.clock
    store = open_store(config)
    try:
        store.hold()
        store.check_tokens()
        async with (
            meta.new_client() as graph_client,
            channel.new_client() as client,
            assets.new_client(config) as assets_client,
        ):
            accounts = Accounts(
                store,
                app.state.tenants,
                graph_client,
                config.graph_api_version,
                open_apps(config, client, clock),
                clock,
            )
            scheduler = Scheduler(
                store=store,
                accounts=accounts,
                consents=Consents(store, accounts, clock),
                notifier=Notifier(config),
                config=config,
                clock=clock,
            )
            app.state.store = store
            app.state.accounts = accounts
            app.state.posts = Posts(store, assets.Assets(assets_client), config, clock)
            app.state.scheduler = scheduler
            scheduler.start()
            logger.info(
                "Service ready. Graph API %s, %d tenants connected.",
                config.graph_api_version,
                len(store.connected()),
            )
            try:
                yield
            finally:
                await scheduler.stop()
                await accounts.close()
    finally:
        store.close()


def create_app(
    config: Settings | None = None, *, tenants: Tenants | None = None, clock: Clock = time.time
) -> FastAPI:
    """The service. Without tenants they come from the settings."""
    config = config or settings
    configure_logging(config.log_format)
    check(config)

    app = FastAPI(
        title="contentgun-publish",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = config
    app.state.clock = clock
    app.state.tenants = tenants or open_tenants(config)

    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(channels.router)
    app.include_router(connect.router)
    app.include_router(posts.router)
    app.include_router(feed.router)
    return app

import asyncio
import logging
from collections.abc import Mapping
from functools import partial

import httpx

from app import linkedin, meta, tiktok, youtube
from app.auth import NOT_ENABLED
from app.channel import App, Tokens
from app.config import Settings
from app.store import INSTAGRAM, LINKEDIN, META, NAMES, TIKTOK, YOUTUBE, Store
from app.tenants import Tenants
from app.times import Clock

logger = logging.getLogger(__name__)

# Longer than a post is worked on, so that no token runs out in the middle of it.
RENEW_BEFORE_S = 60 * 60

Account = meta.Instagram | meta.Facebook | tiktok.TikTok | youtube.YouTube | linkedin.LinkedIn


class NotPossible(Exception):
    """Why something cannot be done on a channel, in a sentence, before its platform was asked for
    it."""


def open_apps(config: Settings, client: httpx.AsyncClient, clock: Clock) -> dict[str, App]:
    """ContentGun's apps at the platforms whose accounts are connected in the browser."""
    kinds = {
        TIKTOK: tiktok.App,
        YOUTUBE: youtube.App,
        LINKEDIN: partial(linkedin.App, version=config.linkedin_api_version),
    }
    return {
        channel: kinds[channel](
            client,
            client_id=client_id,
            secret=secret,
            redirect_url=config.connect_url(channel),
            clock=clock,
        )
        for channel, (client_id, secret) in config.apps.items()
    }


class Accounts:
    """The accounts the tenants publish to, each opened with the token that its platform wants."""

    def __init__(
        self,
        store: Store,
        tenants: Tenants,
        client: httpx.AsyncClient,
        version: str,
        apps: Mapping[str, App],
        clock: Clock,
    ):
        self.apps = apps
        self._store = store
        self._tenants = tenants
        self._client = client
        self._version = version
        self._clock = clock
        self._renewals: dict[tuple[str, str], asyncio.Task[str]] = {}

    async def open(self, tenant: str, channel: str) -> Account:
        """The account that is connected now, which can be another one than some time ago."""
        entry = self._tenants.find(tenant)
        if entry is None or not entry.publish:
            raise NotPossible(NOT_ENABLED)
        accounts = {account.channel: account.id for account in self._store.channels(tenant)}
        if channel not in accounts:
            raise NotPossible(f"{NAMES[channel]} is not connected for this tenant.")
        account_id = accounts[channel]
        if channel not in META:
            return await self.reach(tenant, channel, account_id)
        graph = meta.Graph(self._client, version=self._version, token=self._store.token(tenant))
        if channel == INSTAGRAM:
            return meta.Instagram(graph, account_id)
        return meta.Facebook(await meta.as_page(graph, account_id), account_id)

    async def reach(self, tenant: str, channel: str, account_id: str) -> Account:
        """An account that was connected in the browser, even if its tenant may not publish."""
        if channel not in self.apps:
            raise NotPossible(f"This service has no app at {NAMES[channel]}.")
        access = await self._access(tenant, channel)
        return self.apps[channel].account(account_id, access)

    def can_be_connected(self, tenant: str, channel: str) -> bool:
        """Whether the owner of an account can agree to it once more, and that is of use."""
        entry = self._tenants.find(tenant)
        return entry is not None and entry.publish and channel in self.apps

    async def close(self) -> None:
        """Waits for the tokens that are being renewed, or the new ones would be lost."""
        if self._renewals:
            await asyncio.wait(self._renewals.values())

    async def _access(self, tenant: str, channel: str) -> str:
        """The access token of an account, renewed when it runs out soon."""
        tokens, now = self._store.tokens(tenant, channel), self._clock()
        if tokens.access_until - now >= RENEW_BEFORE_S:
            return tokens.access
        if tokens.refresh is None:
            if tokens.access_until > now:
                return tokens.access
            raise NotPossible(
                f"The consent of the account at {NAMES[channel]} has run out. Connect it again."
            )
        # One at a time and to its end, whoever waits for it: a refresh token can work only once,
        # and with the new one lost, the owner of the account has to agree again.
        key = (tenant, channel)
        if key not in self._renewals:
            self._renewals[key] = asyncio.create_task(self._renew(tenant, channel, tokens))
            self._renewals[key].add_done_callback(lambda _: self._renewals.pop(key))
        return await asyncio.shield(self._renewals[key])

    async def _renew(self, tenant: str, channel: str, before: Tokens) -> str:
        after = await self.apps[channel].renew(before)
        self._store.renew(tenant, channel, before, after)
        logger.info("Renewed the tokens tenant=%s channel=%s", tenant, channel)
        return after.access

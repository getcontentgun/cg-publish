import httpx

from app import meta
from app.auth import NOT_ENABLED
from app.store import INSTAGRAM, Store
from app.tenants import Tenants


class NotPossible(Exception):
    """Why something cannot be done at Meta, in a sentence, before Meta was asked for it."""


class Accounts:
    """The accounts the tenants publish to, each opened with the token that Meta wants for it."""

    def __init__(self, store: Store, tenants: Tenants, client: httpx.AsyncClient, version: str):
        self._store = store
        self._tenants = tenants
        self._client = client
        self._version = version

    async def open(self, tenant: str, channel: str) -> meta.Instagram | meta.Facebook:
        """The account that is connected now, which can be another one than some time ago."""
        entry = self._tenants.find(tenant)
        if entry is None or not entry.publish:
            raise NotPossible(NOT_ENABLED)
        connection, token = self._store.connection(tenant), self._store.token(tenant)
        accounts = {} if connection is None else {a.channel: a.id for a in connection.channels}
        if token is None or channel not in accounts:
            raise NotPossible(f"{channel.capitalize()} is not connected for this tenant.")
        graph = meta.Graph(self._client, version=self._version, token=token)
        account_id = accounts[channel]
        if channel == INSTAGRAM:
            return meta.Instagram(graph, account_id)
        return meta.Facebook(await meta.as_page(graph, account_id), account_id)

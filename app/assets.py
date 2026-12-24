import logging
from collections.abc import Sequence

import httpx

from app.auth import TENANT_HEADER
from app.concurrency import each
from app.config import Settings
from app.errors import ApiError, as_sentence
from app.store import Medium

logger = logging.getLogger(__name__)

TIMEOUT_S = 20.0
CONCURRENCY = 4
REFUSALS = (400, 404, 409, 410, 422)
UNAVAILABLE = "The storage of the media is not available, retry later."


def new_client(
    config: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        base_url=config.assets_base_url,
        headers={"Authorization": f"Bearer {config.assets_keep_key.strip()}"},
        timeout=TIMEOUT_S,
        trust_env=False,
    )


class Assets:
    """contentgun-assets, the one service with access to the storage. It keeps the media of a post
    until the post is out: an output on its own is gone after a day."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def keep(self, tenant: str, source_urls: Sequence[str], until: int) -> tuple[Medium, ...]:
        """The media behind the URLs of outputs, kept until a time. Asking again for one that is
        kept already prolongs it."""

        async def one(_: int, source_url: str) -> Medium:
            return await self._keep(tenant, source_urls.index(source_url) + 1, source_url, until)

        kept = await each(list(dict.fromkeys(source_urls)), one, CONCURRENCY)
        by_source = {medium.source_url: medium for medium in kept}
        return tuple(by_source[source_url] for source_url in source_urls)

    async def _keep(self, tenant: str, number: int, source_url: str, until: int) -> Medium:
        try:
            response = await self._client.post(
                "/v1/files/keep",
                headers={TENANT_HEADER: tenant},
                json={"url": source_url, "until": until},
            )
        except httpx.RequestError as error:
            logger.warning("No media kept for tenant=%s: %s", tenant, type(error).__name__)
            raise ApiError(503, UNAVAILABLE) from None
        try:
            body = response.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else {}
        url, expires_at, said = body.get("url"), body.get("expires_at"), body.get("error")
        if response.is_success and isinstance(url, str) and isinstance(expires_at, int):
            return Medium(source_url, url, expires_at)
        if response.status_code in REFUSALS and isinstance(said, str) and said:
            raise ApiError(400, f"media: Image {number} cannot be used. {as_sentence(said)}")
        logger.warning("No media kept for tenant=%s: HTTP %d", tenant, response.status_code)
        raise ApiError(503, UNAVAILABLE)

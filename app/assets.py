import logging
from collections.abc import Mapping
from typing import Any

import httpx

from app.auth import TENANT_HEADER
from app.concurrency import each
from app.config import Settings
from app.errors import ApiError, as_sentence
from app.files import is_video
from app.store import Medium

logger = logging.getLogger(__name__)

TIMEOUT_S = 20.0
# A video has up to 300 MB. The remote MCP server waits 120 seconds for the answer to its request.
VIDEO_TIMEOUT_S = 100.0
CONCURRENCY = 4
REFUSALS = (400, 404, 409, 410, 422)
UNAVAILABLE = "The storage of the media is not available, retry later."
NO_JPEG = (
    "media: TikTok takes no PNG, and contentgun-assets does not make JPEG copies yet. Leave tiktok "
    "out, or give a video."
)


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


def _length_and_size(body: dict[str, Any]) -> dict[str, Any] | None:
    """What contentgun-assets says about a video, or None if it is not all there."""
    video = body.get("video")
    video = video if isinstance(video, dict) else {}
    kinds = {"seconds": int | float, "width": int, "height": int}
    if all(isinstance(video.get(name), kind) and video[name] > 0 for name, kind in kinds.items()):
        return {name: video[name] for name in kinds}
    return None


class Assets:
    """contentgun-assets, the one service with access to the storage. It keeps the media of a post
    until the post is out: an output on its own is gone after a day."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def keep(
        self, tenant: str, names: Mapping[str, str], until: int, *, jpeg: bool = False
    ) -> dict[str, Medium]:
        """The media behind the URLs of outputs, kept until a time. names says for each URL what a
        refusal calls it. With jpeg, each picture is kept as a JPEG as well. Asking again for one
        that is kept already prolongs it."""

        async def one(_: int, source_url: str) -> Medium:
            return await self._keep(tenant, names[source_url], source_url, until, jpeg)

        kept = await each(list(names), one, CONCURRENCY)
        return {medium.source_url: medium for medium in kept}

    async def _keep(
        self, tenant: str, name: str, source_url: str, until: int, jpeg: bool
    ) -> Medium:
        # Only with a use for it: an older contentgun-assets refuses the field.
        wanted = {"jpeg": True} if jpeg else {}
        try:
            response = await self._client.post(
                "/v1/files/keep",
                headers={TENANT_HEADER: tenant},
                json={"url": source_url, "until": until} | wanted,
                timeout=VIDEO_TIMEOUT_S if is_video(source_url) else TIMEOUT_S,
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
        details = _length_and_size(body) if is_video(source_url) else {}
        if jpeg:
            jpeg_url = body.get("jpeg_url")
            details = {"jpeg_url": jpeg_url}
            unknown = str(said).startswith("jpeg:")
            if unknown or (response.is_success and not isinstance(jpeg_url, str)):
                raise ApiError(400, NO_JPEG)
        if (
            response.is_success
            and isinstance(url, str)
            and isinstance(expires_at, int)
            and details is not None
        ):
            return Medium(source_url, url, expires_at, **details)
        if response.status_code in REFUSALS and isinstance(said, str) and said:
            raise ApiError(400, f"{name} cannot be used. {as_sentence(said)}")
        logger.warning("No media kept for tenant=%s: HTTP %d", tenant, response.status_code)
        raise ApiError(503, UNAVAILABLE)

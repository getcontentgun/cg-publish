import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(frozen=True)
class Kept:
    tenant: str
    url: str
    until: int
    jpeg: bool = False


class FakeAssets:
    """The one route of contentgun-assets the service uses, POST /v1/files/keep. It records every
    request, and answers with what answer() queued before it answers as when all is well."""

    def __init__(self) -> None:
        self.calls: list[Kept] = []
        self.requests: list[httpx.Request] = []
        self.gate: asyncio.Event | None = None
        self.video: dict[str, Any] = {"seconds": 42.5, "width": 1080, "height": 1920}
        # An older contentgun-assets refuses the field, like every one that it does not know.
        self.knows_jpeg = True
        self._queued: list[httpx.Response | Exception] = []

    def answer(self, *answers: httpx.Response | Exception) -> None:
        self._queued.extend(answers)

    @staticmethod
    def url_of(tenant: str, source_url: str) -> str:
        """Where the kept copy of an output lies: the same place every time."""
        token = hashlib.sha256(source_url.encode()).hexdigest()[:32]
        return f"https://files.example/p/{tenant}/{token}/{source_url.rpartition('/')[2]}"

    @staticmethod
    def jpeg_of(url: str) -> str:
        return f"{url.removesuffix('.png')}.jpg"

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, str(request.url)) == ("POST", "http://assets.example/v1/files/keep")
        body = json.loads(request.content)
        tenant = request.headers["x-contentgun-tenant"]
        self.requests.append(request)
        self.calls.append(Kept(tenant, body["url"], body["until"], body.get("jpeg", False)))
        if self.gate is not None:
            await self.gate.wait()
        if self._queued:
            queued = self._queued.pop(0)
            if isinstance(queued, Exception):
                raise queued
            return queued
        if "jpeg" in body and not self.knows_jpeg:
            error = "jpeg: Extra inputs are not permitted."
            return httpx.Response(400, json={"ok": False, "error": error})
        kept = {"url": self.url_of(tenant, body["url"]), "expires_at": body["until"]}
        video = {"video": self.video} if body["url"].endswith(".mp4") else {}
        jpeg = {"jpeg_url": self.jpeg_of(kept["url"])} if body.get("jpeg") else {}
        return httpx.Response(200, json={"ok": True} | kept | video | jpeg)

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import httpx

PAGE_ID = "1234567890"
INSTAGRAM_ID = "17841400000000000"
TOKEN = "system-user-token-of-the-test-suite"
PAGE_TOKEN = "page-token-of-the-test-suite"


def failure(
    status: int = 400,
    code: int | None = 100,
    message: str = "Invalid parameter",
    **error: Any,
) -> httpx.Response:
    """An error the way Meta words it."""
    if code is not None:
        error["code"] = code
    return httpx.Response(status, json={"error": {"message": message, **error}})


@dataclass(frozen=True)
class Call:
    """One request. kind is the edge a POST goes to, or edit when it goes to the object itself, the
    first field a GET asks for, or delete."""

    kind: str
    path: str
    body: dict[str, Any]
    request: httpx.Request


class FakeGraph:
    """The part of the Graph API the service uses, with its containers. It records every request,
    and answers with what answer() queued for that kind of request before it answers as Meta
    does when all is well."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.slept: list[float] = []
        self.page: dict[str, Any] = {
            "name": "Acme GmbH",
            "instagram_business_account": {"id": INSTAGRAM_ID, "username": "acme"},
            "id": PAGE_ID,
        }
        self.page_token: str | None = PAGE_TOKEN
        self.granted = [("pages_manage_posts", "granted"), ("instagram_basic", "granted")]
        self.tasks = {PAGE_ID: ["MODERATE", "CREATE_CONTENT"]}
        self.images: dict[str, str] = {}
        self.statuses: dict[str, list[str]] = {}
        self.most_at_once = 0
        self._at_once = 0
        self._queued: dict[str, list[httpx.Response | Exception]] = defaultdict(list)
        self._held: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self._ids = 0

    def answer(self, kind: str, *answers: httpx.Response | Exception) -> None:
        self._queued[kind].extend(answers)

    def hold(self, kind: str) -> tuple[asyncio.Event, asyncio.Event]:
        """Lets requests of a kind wait. The first event says that one has come in, setting the
        second one lets them go on."""
        self._held[kind] = asyncio.Event(), asyncio.Event()
        return self._held[kind]

    @property
    def kinds(self) -> list[str]:
        return [call.kind for call in self.calls]

    def bodies(self, kind: str) -> list[dict[str, Any]]:
        return [call.body for call in self.calls if call.kind == kind]

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        await asyncio.sleep(0)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self._at_once += 1
        self.most_at_once = max(self.most_at_once, self._at_once)
        try:
            await asyncio.sleep(0)
            return await self._respond(request)
        finally:
            self._at_once -= 1

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        version, _, path = request.url.path.lstrip("/").partition("/")
        assert (request.url.host, version) == ("graph.facebook.com", "v27.0")
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST":
            kind = path.rpartition("/")[2] if "/" in path else "edit"
        elif request.method == "GET":
            kind = request.url.params["fields"].partition(",")[0]
        else:
            kind = request.method.lower()
        self.calls.append(Call(kind, path, body, request))
        if kind in self._held:
            arrived, go_on = self._held[kind]
            arrived.set()
            await go_on.wait()
        if self._queued[kind]:
            queued = self._queued[kind].pop(0)
            if isinstance(queued, Exception):
                raise queued
            return queued
        return httpx.Response(200, json=getattr(self, f"_{kind}")(path, body))

    def _new_id(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}{self._ids}"

    def _name(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.page

    def _access_token(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        token = {} if self.page_token is None else {"access_token": self.page_token}
        return {"id": path, **token}

    def _media(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        container = self._new_id("container-")
        self.images[container] = body.get("image_url", "")
        return {"id": container}

    def _status_code(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        left = self.statuses.get(path, ["FINISHED"])
        status = left.pop(0) if len(left) > 1 else left[0]
        code, _, detail = status.partition(" ")
        return {"status_code": code, "id": path} | ({"status": detail} if detail else {})

    def _media_publish(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.statuses[body["creation_id"]] = ["PUBLISHED"]
        return {"id": self._new_id("media-")}

    def _photos(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        photo = self._new_id("photo-")
        self.images[photo] = body["url"]
        return {"id": photo} | ({"post_id": f"{PAGE_ID}_{photo}"} if body["published"] else {})

    def _feed(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"id": self._new_id(f"{PAGE_ID}_")}

    def _edit(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"success": True}

    def _comments(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"id": self._new_id("comment-")}

    def _permission(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"data": [{"permission": name, "status": state} for name, state in self.granted]}

    def _tasks(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"data": [{"id": page, "tasks": tasks} for page, tasks in self.tasks.items()]}

    def _id(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"id": path}

    def _permalink(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"permalink": f"https://www.instagram.com/p/{path}/", "id": path}

    def _permalink_url(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"permalink_url": f"https://www.facebook.com/{path}", "id": path}

    def _delete(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"success": True}

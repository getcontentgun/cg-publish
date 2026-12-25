import asyncio
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import httpx

PAGE_ID = "1234567890"
INSTAGRAM_ID = "17841400000000000"
TOKEN = "system-user-token-of-the-test-suite"
PAGE_TOKEN = "page-token-of-the-test-suite"
PICTURE = b"the bytes of a picture"

# The status of a video and of its phases uploading, processing and publishing.
VIDEO_STATES = {
    "started": ("processing", "not_started", "not_started", "not_started"),
    "uploading": ("processing", "in_progress", "not_started", "not_started"),
    "uploaded": ("upload_complete", "complete", "not_started", "not_started"),
    "lost": ("upload_failed", "error", "not_started", "not_started"),
    "processing": ("processing", "complete", "in_progress", "not_started"),
    "broken": ("error", "complete", "error", "not_started"),
    "draft": ("ready", "complete", "complete", "complete draft"),
    "refused": ("ready", "complete", "complete", "complete error"),
    "published": ("ready", "complete", "completed", "complete published"),
}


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
    first field a GET asks for, insights or delete. The steps of a reel are start, upload and
    finish, and file is a file of the storage."""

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
        # What a video goes through after its upload and after the request that publishes it.
        self.fetched = ["uploaded"]
        self.processed = ["published"]
        self.videos: dict[str, list[str]] = {"video-a": ["published"]}
        # What is out already, the latest first.
        self.out = {
            f"{INSTAGRAM_ID}/media": [
                {"media_type": "CAROUSEL_ALBUM", "id": "media-a"},
                {"media_type": "IMAGE", "id": "media-b"},
                {"media_type": "CAROUSEL_ALBUM", "id": "media-c"},
                {"media_type": "VIDEO", "id": "media-d"},
            ],
            f"{PAGE_ID}/published_posts": [{"id": f"{PAGE_ID}_a"}, {"id": f"{PAGE_ID}_b"}],
            f"{PAGE_ID}/video_reels": [{"id": "video-a"}, {"id": "video-b"}],
        }
        self.totals = {
            "views": 1520,
            "reach": 1103,
            "likes": 48,
            "comments": 5,
            "shares": 9,
            "saved": 12,
            "post_media_view": 310,
            "post_total_media_view_unique": 280,
        }
        self.reactions: dict[str, Any] = {
            "reactions": {"data": [], "summary": {"total_count": 14}},
            "comments": {"data": [], "summary": {"total_count": 0}},
            "shares": {"count": 1},
        }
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

    @staticmethod
    def _read(request: httpx.Request) -> Call:
        address = f"{request.url.host}{request.url.path}"
        if address.startswith("files.example/"):
            return Call("file", address, {}, request)
        if address.startswith("rupload.facebook.com/video-upload/v27.0/"):
            return Call("upload", address.rpartition("/")[2], {}, request)
        assert address.startswith("graph.facebook.com/v27.0/")
        path = address.removeprefix("graph.facebook.com/v27.0/")
        if request.method == "GET":
            body = dict(request.url.params)
            kind = re.split(r"[.,]", body["fields"])[0] if "fields" in body else "insights"
            return Call(kind, path, body, request)
        form = request.headers.get("content-type", "").startswith("multipart/form-data")
        body = json.loads(request.content) if request.content and not form else {}
        if request.method == "POST":
            kind = body.get("upload_phase") or (path.rpartition("/")[2] if "/" in path else "edit")
        else:
            kind = request.method.lower()
        return Call(kind, path, body, request)

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        call = self._read(request)
        kind, path, body = call.kind, call.path, call.body
        self.calls.append(call)
        if kind in self._held:
            arrived, go_on = self._held[kind]
            arrived.set()
            await go_on.wait()
        if self._queued[kind]:
            queued = self._queued[kind].pop(0)
            if isinstance(queued, Exception):
                raise queued
            return queued
        if kind == "file":
            return httpx.Response(200, content=PICTURE)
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

    def _start(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        video = self._new_id("video-")
        self.videos[video] = ["started"]
        return {"video_id": video, "upload_url": f"https://rupload.facebook.com/{video}"}

    def _upload(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.videos[path] = [*self.fetched]
        return {"success": True}

    def _finish(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.videos[body["video_id"]] = [*self.processed]
        return {"success": True}

    def _status(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        left = self.videos[path]
        state, _, said = (left.pop(0) if len(left) > 1 else left[0]).partition(" ")
        video, uploading, processing, publishing = VIDEO_STATES[state]
        status = {
            "video_status": video,
            "uploading_phase": {"status": uploading},
            "processing_phase": {"status": processing},
            "publishing_phase": dict(
                zip(("status", "publish_status"), publishing.split(), strict=False)
            ),
        }
        if said:
            status["processing_phase"]["errors"] = [{"message": said}]
        return {"status": status, "id": path}

    def _post_id(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"post_id": f"post-of-{path}", "id": path}

    def _list(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"data": self.out[path]}

    _media_type = _created_time = _updated_time = _list

    def _thumbnails(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"success": True}

    def _insights(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        def entry(name: str, period: str, value: int) -> dict[str, Any]:
            return {"name": name, "period": period, "values": [{"value": value}]}

        named = [name for name in body["metric"].split(",") if name in self.totals]
        lifetime = [entry(name, "lifetime", self.totals[name]) for name in named]
        return {"data": [entry(name, "day", 0) for name in named] + lifetime}

    def _reactions(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self.reactions | {"id": path}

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
        video = path.startswith("video-")
        address = f"/reel/{path}/" if video else f"https://www.facebook.com/{path}"
        return {"permalink_url": address, "id": path}

    def _delete(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return {"success": True}

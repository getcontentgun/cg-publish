import json
import re
from typing import Any
from urllib.parse import parse_qsl

import httpx

from tests.fake_platform import Call, FakePlatform

CHANNEL_ID = "UC-channel-of-the-test-suite"
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id="
GRAIN = 256 * 1024
PART = re.compile(r"bytes (?:([0-9]+)-([0-9]+)|\*)/([0-9]+)")
KINDS = {
    "GET www.googleapis.com/youtube/v3/channels": "channels",
    "GET www.googleapis.com/youtube/v3/videos": "video",
    "POST www.googleapis.com/upload/youtube/v3/videos": "start",
    "PUT www.googleapis.com/upload/youtube/v3/videos": "part",
    "POST www.googleapis.com/upload/youtube/v3/thumbnails/set": "cover",
    "POST www.googleapis.com/youtube/v3/commentThreads": "comment",
    "POST oauth2.googleapis.com/token": "token",
    "POST oauth2.googleapis.com/revoke": "revoke",
}


def refusal(status: int, reason: str, message: str = "No.") -> httpx.Response:
    """An error the way the YouTube Data API words it."""
    error = {"code": status, "message": message, "errors": [{"reason": reason}]}
    return httpx.Response(status, json={"error": error})


class FakeYouTube(FakePlatform):
    """The part of Google that the service uses, with its upload sessions. A video is on the channel
    once a session has all of its bytes. The question how far a session is counts as ask, and a
    refresh token turns token into refresh."""

    def __init__(self) -> None:
        super().__init__()
        self.scope = (
            "https://www.googleapis.com/auth/youtube.force-ssl "
            "https://www.googleapis.com/auth/yt-analytics.readonly"
        )
        # Whether the refresh token still counts.
        self.consent = True
        self.channels: list[dict[str, Any]] = [
            {"id": CHANNEL_ID, "snippet": {"title": "Acme Films"}}
        ]
        # What the sessions have got, and what came out of the complete ones by the id of the video.
        self.sessions: dict[str, bytes] = {}
        self.videos: dict[str, bytes] = {}
        # What a video goes through once it is complete: its uploadStatus, for one that is refused
        # or broken with the reason behind it.
        self.states = ["uploaded", "processed"]
        self.statistics = {
            "viewCount": "310",
            "likeCount": "14",
            "favoriteCount": "0",
            "commentCount": "2",
        }
        self._tokens = 0

    def _read(self, request: httpx.Request) -> Call:
        url = request.url
        kind, body = KINDS[f"{request.method} {url.host}{url.path}"], dict(url.params)
        if url.host == "oauth2.googleapis.com":
            body = dict(parse_qsl(request.content.decode()))
            kind = "refresh" if "refresh_token" in body else kind
        elif kind == "part":
            first, last, size = PART.fullmatch(request.headers["content-range"]).groups()
            kind = "ask" if first is None else kind
            body = None if first is None else (int(first), int(last), int(size))
        elif kind == "cover":
            body |= {"picture": request.content}
        elif request.method == "POST":
            body |= json.loads(request.content)
        return Call(kind, str(url), body, request)

    def _respond(self, call: Call) -> httpx.Response:
        return getattr(self, f"_{call.kind}")(call)

    def _token(self, call: Call) -> httpx.Response:
        self._tokens += 1
        self.consent = True
        first = call.kind == "token"
        body = {
            "access_token": f"ya29.{self._tokens}",
            "expires_in": 3599,
            "scope": self.scope,
            "token_type": "Bearer",
        }
        return httpx.Response(200, json=body | ({"refresh_token": "1//refresh"} if first else {}))

    def _refresh(self, call: Call) -> httpx.Response:
        if not self.consent:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return self._token(call)

    def _revoke(self, call: Call) -> httpx.Response:
        self.consent = False
        return httpx.Response(200)

    def _channels(self, call: Call) -> httpx.Response:
        return httpx.Response(200, json={"items": self.channels} if self.channels else {})

    def _start(self, call: Call) -> httpx.Response:
        session = f"{SESSION}{len(self.sessions) + 1}"
        self.sessions[session] = b""
        return httpx.Response(200, headers={"Location": session})

    def _part(self, call: Call) -> httpx.Response:
        (first, last, size), data = call.body, call.request.content
        assert first == len(self.sessions[call.path])
        assert len(data) == last - first + 1
        assert last == size - 1 or len(data) % GRAIN == 0
        self.sessions[call.path] += data
        return self._progress(call.path, size)

    def _ask(self, call: Call) -> httpx.Response:
        size = call.request.headers["content-range"].rpartition("/")[2]
        return self._progress(call.path, int(size))

    def _progress(self, session: str, size: int) -> httpx.Response:
        data = self.sessions[session]
        if len(data) < size:
            headers = {"Range": f"bytes=0-{len(data) - 1}"} if data else {}
            return httpx.Response(308, headers=headers)
        video_id = f"video-{session.rpartition('=')[2]}"
        self.videos[video_id] = data
        return httpx.Response(200, json={"id": video_id, "kind": "youtube#video"})

    def _video(self, call: Call) -> httpx.Response:
        wanted = call.body["id"].split(",")
        assert len(wanted) <= 50
        items = [
            {"id": video_id} | self._told(call.body["part"])
            for video_id in wanted
            if video_id in self.videos
        ]
        return httpx.Response(200, json={"kind": "youtube#videoListResponse", "items": items})

    def _told(self, parts: str) -> dict[str, Any]:
        if parts == "id":
            return {}
        if parts == "statistics":
            return {"statistics": self.statistics}
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        status, _, reason = state.partition(" ")
        details = {"rejected": "rejectionReason", "failed": "failureReason"}
        told = {"uploadStatus": status} | ({details[status]: reason} if reason else {})
        return {"status": told}

    def _cover(self, call: Call) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    def _comment(self, call: Call) -> httpx.Response:
        return httpx.Response(200, json={"id": "comment-1"})

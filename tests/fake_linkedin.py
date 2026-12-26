import json
import re
from typing import Any
from urllib.parse import parse_qsl

import httpx

from tests.fake_platform import Call, FakePlatform

MEMBER_ID = "member-of-the-test-suite"
MEMBER = f"urn:li:person:{MEMBER_ID}"
POST = "urn:li:share:1"
UPLOADS = "www.linkedin.com/dms-uploads/"
PART_BYTES = 4 * 1024 * 1024
KINDS = {
    r"POST www\.linkedin\.com/oauth/v2/accessToken": "token",
    r"GET api\.linkedin\.com/v2/userinfo": "member",
    r"POST api\.linkedin\.com/rest/(videos|images|documents)\?action=initializeUpload": "begin",
    r"PUT www\.linkedin\.com/dms-uploads/.+": "upload",
    r"POST api\.linkedin\.com/rest/videos\?action=finalizeUpload": "finalize",
    r"GET api\.linkedin\.com/rest/videos/.+": "video",
    r"POST api\.linkedin\.com/rest/posts": "post",
    r"POST api\.linkedin\.com/rest/socialActions/.+/comments": "comment",
}


def refusal(status: int, message: str = "No") -> httpx.Response:
    """An error the way LinkedIn words it."""
    return httpx.Response(status, json={"status": status, "code": "NO", "message": message})


class FakeLinkedIn(FakePlatform):
    """The part of LinkedIn that the service uses. uploads is what came to each upload address."""

    def __init__(self) -> None:
        super().__init__()
        self.scope = "openid,profile,w_member_social"
        # What a video goes through after its upload, for one that is broken with the reason.
        self.states = ["PROCESSING", "AVAILABLE"]
        self.uploads: dict[str, bytes] = {}

    def _read(self, request: httpx.Request) -> Call:
        address = f"{request.url.host}{request.url.raw_path.decode()}"
        asked = f"{request.method} {address}"
        kind = next(kind for pattern, kind in KINDS.items() if re.fullmatch(pattern, asked))
        if kind == "token":
            body = dict(parse_qsl(request.content.decode()))
        elif kind == "upload":
            body = request.content
        else:
            body = json.loads(request.content) if request.content else {}
        return Call(kind, address, body, request)

    def _respond(self, call: Call) -> httpx.Response:
        return getattr(self, f"_{call.kind}")(call)

    def _token(self, call: Call) -> httpx.Response:
        body = {"access_token": "AQX-access", "expires_in": 5183999, "scope": self.scope}
        return httpx.Response(200, json=body | {"token_type": "Bearer"})

    def _member(self, call: Call) -> httpx.Response:
        return httpx.Response(200, json={"sub": MEMBER_ID, "name": "Ada Acme"})

    def _begin(self, call: Call) -> httpx.Response:
        kind = call.path.partition("/rest/")[2].partition("s?")[0]
        wanted: dict[str, Any] = call.body["initializeUploadRequest"]
        value: dict[str, Any] = {kind: f"urn:li:{kind}:1"}
        if kind == "video":
            size = wanted["fileSizeBytes"]
            value["uploadToken"] = "token-of-the-upload"
            value["uploadInstructions"] = [
                {
                    "uploadUrl": f"https://{UPLOADS}video/part/{first // PART_BYTES}",
                    "firstByte": first,
                    "lastByte": first + PART_BYTES - 1,
                }
                for first in range(0, size, PART_BYTES)
            ]
            if wanted["uploadThumbnail"]:
                value["thumbnailUploadUrl"] = f"https://{UPLOADS}video/thumbnail"
        else:
            value["uploadUrl"] = f"https://{UPLOADS}{kind}"
        return httpx.Response(200, json={"value": value})

    def _upload(self, call: Call) -> httpx.Response:
        self.uploads[call.path.removeprefix(UPLOADS)] = call.body
        name = call.path.rpartition("/")[2]
        return httpx.Response(200, headers={"ETag": f"/ambry/{name}"})

    def _finalize(self, call: Call) -> httpx.Response:
        return httpx.Response(200)

    def _video(self, call: Call) -> httpx.Response:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        status, _, reason = state.partition(" ")
        told = {"processingFailureReason": reason} if reason else {}
        return httpx.Response(200, json={"id": "urn:li:video:1", "status": status} | told)

    def _post(self, call: Call) -> httpx.Response:
        return httpx.Response(201, headers={"x-restli-id": POST})

    def _comment(self, call: Call) -> httpx.Response:
        return httpx.Response(201, json={"id": "1"})

import json
from typing import Any

import httpx

from tests.fake_platform import Call, FakePlatform

OPEN_ID = "open-id-of-the-test-suite"
POST_ID = "7012345678901234567"
KINDS = {
    "tt_user/oauth2/token/": "token",
    "tt_user/oauth2/refresh_token/": "refresh",
    "tt_user/oauth2/revoke/": "revoke",
    "business/get/": "account",
    "business/video/settings/": "settings",
    "business/video/publish/": "video",
    "business/photo/publish/": "photo",
    "business/publish/status/": "status",
    "business/video/list/": "posts",
}


def refusal(code: int, message: str = "No", status: int = 200) -> httpx.Response:
    """A failure the way TikTok words it, which comes with HTTP 200 as well."""
    return httpx.Response(status, json={"code": code, "message": message, "data": {}})


class FakeTikTok(FakePlatform):
    """The part of the Accounts API that the service uses."""

    def __init__(self) -> None:
        super().__init__()
        self.scope = "user.info.basic,user.info.username,video.publish,video.list,video.insights"
        self.settings: dict[str, Any] = {
            "comment_disabled": False,
            "duet_disabled": False,
            "max_video_post_duration_sec": 600,
            "privacy_level_options": ["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"],
            "stitch_disabled": False,
        }
        # What a post goes through after the request that publishes it: a status, for one that
        # failed with the reason behind it.
        self.states = ["PROCESSING_DOWNLOAD", "PUBLISH_COMPLETE"]
        # How often TikTok is asked about a post that is out before it tells the id.
        self.asked_in_vain = 0
        self.post: dict[str, Any] = {
            "item_id": POST_ID,
            "share_url": f"https://www.tiktok.com/@acme/video/{POST_ID}?utm_campaign=tt4d_open_api",
            "video_views": 1231,
            "reach": 154,
            "likes": 10,
            "comments": 2,
            "shares": 0,
            "favorites": 3,
        }
        self._tokens = 0

    def _read(self, request: httpx.Request) -> Call:
        address = f"{request.url.host}{request.url.path}"
        path = address.removeprefix("business-api.tiktok.com/open_api/v1.3/")
        asks = request.method == "GET"
        body = dict(request.url.params) if asks else json.loads(request.content)
        return Call(KINDS[path], path, body, request)

    def _respond(self, call: Call) -> httpx.Response:
        data = getattr(self, f"_{call.kind}")(call.body)
        return httpx.Response(200, json={"code": 0, "message": "OK", "data": data})

    def _token(self, body: dict[str, Any]) -> dict[str, Any]:
        self._tokens += 1
        return {
            "access_token": f"act.{self._tokens}",
            "expires_in": 86400,
            "open_id": OPEN_ID,
            "refresh_token": f"rft.{self._tokens}",
            "refresh_token_expires_in": 31536000,
            "scope": self.scope,
            "token_type": "Bearer",
        }

    _refresh = _token

    def _revoke(self, body: dict[str, Any]) -> dict[str, Any]:
        return {}

    def _account(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"username": "acme", "display_name": "Acme GmbH"}

    def _settings(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.settings

    def _video(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"share_id": f"v_pub_url~v2.{len(self.bodies('video') + self.bodies('photo'))}"}

    _photo = _video

    def _status(self, body: dict[str, Any]) -> dict[str, Any]:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        status, _, reason = state.partition(" ")
        if status != "PUBLISH_COMPLETE":
            return {"status": status} | ({"reason": reason} if reason else {})
        if self.asked_in_vain:
            self.asked_in_vain -= 1
            return {"status": status}
        return {"status": status, "post_ids": [POST_ID]}

    def _posts(self, body: dict[str, Any]) -> dict[str, Any]:
        wanted = json.loads(body["filters"])["video_ids"]
        fields = json.loads(body["fields"])
        found = [self.post] if self.post["item_id"] in wanted else []
        return {"videos": [{name: post[name] for name in fields} for post in found]}

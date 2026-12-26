"""TikTok: the consent of the owner of an account, and the Accounts API of TikTok for Business."""

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from app import channel
from app.answers import count, mapping, mappings, string
from app.channel import (
    CONNECT_AGAIN,
    PRIVATE,
    PUBLIC,
    ChannelError,
    Content,
    NotAgreed,
    Numbers,
    Prepared,
    SignIn,
    Sleep,
    Tokens,
    repeat,
    scrub,
    send,
)
from app.errors import as_sentence

logger = logging.getLogger(__name__)

CONSENT_URL = "https://www.tiktok.com/v2/auth/authorize"
API_URL = "https://business-api.tiktok.com/open_api/v1.3"
SCOPES = ("user.info.basic", "user.info.username", "video.publish", "video.list")
TIMEOUT_S = 30.0
PUBLISH_TIMEOUT_S = 120.0
RETRY_DELAYS_S = (2.0, 10.0, 30.0)
# Half an hour in all. TikTok fetches the media only now, and then works on them.
POLL_DELAYS_S = (5.0, 10.0, 15.0, 30.0, *(60.0,) * 29)
# Five minutes in all. By TikTok's docs it can take three until it tells the id of a post.
ID_DELAYS_S = (5.0, 10.0, 15.0, 30.0, *(60.0,) * 4)

PRIVACY = {
    PUBLIC: "PUBLIC_TO_EVERYONE",
    "friends": "MUTUAL_FOLLOW_FRIENDS",
    "followers": "FOLLOWER_OF_CREATOR",
    PRIVATE: "SELF_ONLY",
}
METRICS = {
    "views": "video_views",
    "reach": "reach",
    "likes": "likes",
    "comments": "comments",
    "shares": "shares",
    "saves": "favorites",
}

OK = 0
COMPLETE = "PUBLISH_COMPLETE"
FAILED = "FAILED"
UNCLEAR_CODES = frozenset({50000, 50002, 51305})
TEMPORARY_CODES = frozenset({40016, 40100, 40132, 40133, 40201, 40202, 40902, 40903, 40913, 60001})
NO_CONSENT = f"The consent is no longer valid. {CONNECT_AGAIN}"
# What a code of TikTok, or the reason for a failed post, means for the one who posts. TikTok's
# answers themselves say it to developers only.
MEANINGS = {
    40102: NO_CONSENT,
    40103: NO_CONSENT,
    40104: NO_CONSENT,
    40105: NO_CONSENT,
    40107: NO_CONSENT,
    40118: "TikTok has not approved ContentGun's app for this yet.",
    "auth_removed": f"The owner of the account has taken the consent back. {CONNECT_AGAIN}",
    "duration_check_failed": "TikTok does not take a video of this length.",
    "file_format_check_failed": "TikTok does not take this format of a file.",
    "frame_rate_check_failed": "TikTok takes a video with 23 to 60 frames per second.",
    "photo_pull_failed": "TikTok could not fetch the images.",
    "picture_size_check_failed": "TikTok does not take media of this size.",
    "publish_cancelled": "The post was cancelled at TikTok.",
    "spam_risk": "TikTok takes the post for spam.",
    "spam_risk_text": "TikTok takes the text for spam.",
    "spam_risk_too_many_posts": "The account has published as many posts as it may in 24 hours.",
    "spam_risk_user_banned_from_posting": "TikTok has banned the account from posting.",
    "video_pull_failed": "TikTok could not fetch the video.",
}


class TikTokError(ChannelError):
    """A request to TikTok that failed."""


@dataclass(frozen=True)
class Limits:
    """What an account may publish right now. Its owner decides that in the app of TikTok."""

    privacy: tuple[str, ...]
    comments: bool
    duet: bool
    stitch: bool
    max_seconds: int | None


async def _ask(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    *secrets: str,
    timeout_s: float = TIMEOUT_S,
    **content: Any,
) -> dict[str, Any]:
    """What TikTok answers to one request. A failure comes with HTTP 200 as well, so its code
    decides."""
    response = await send(
        client,
        method,
        f"{API_URL}/{path}",
        to="TikTok",
        failure=TikTokError,
        timeout_s=timeout_s,
        **content,
    )
    try:
        body = mapping(response.json())
    except ValueError:
        body = {}
    status, code = response.status_code, count(body, "code")
    if response.is_success and code == OK:
        return mapping(body.get("data"))
    unclear = status >= 500 or code in UNCLEAR_CODES or (response.is_success and code is None)
    numbers = [] if response.is_success and code is not None else [f"HTTP {status}"]
    numbers += [] if code is None else [f"code {code}"]
    message = f"TikTok {'failed' if unclear else 'rejected the request'} ({', '.join(numbers)})"
    detail = MEANINGS.get(code) or scrub(string(body, "message") or "", *secrets)
    raise TikTokError(
        f"{message}: {as_sentence(detail)}" if detail else f"{message}.",
        temporary=unclear or status == 429 or code in TEMPORARY_CODES,
        unclear=unclear,
    )


class App(channel.App):
    platform = "TikTok"
    failure = TikTokError

    def consent_url(self, state: str) -> str:
        query = {
            "client_key": self._client_id,
            "scope": ",".join(SCOPES),
            "response_type": "code",
            "redirect_uri": self._redirect_url,
            "state": state,
            # Without it, TikTok skips the page for an account that has agreed before, and nobody
            # sees which account that is.
            "disable_auto_auth": "1",
        }
        return f"{CONSENT_URL}?{urlencode(query)}"

    async def sign_in(self, code: str) -> SignIn:
        data = await self._send(
            "tt_user/oauth2/token/",
            code,
            grant_type="authorization_code",
            auth_code=code,
            redirect_uri=self._redirect_url,
        )
        tokens, account_id = self._tokens(data), string(data, "open_id")
        missing = [scope for scope in SCOPES if scope not in str(data.get("scope")).split(",")]
        if missing:
            raise NotAgreed(f"The consent lacks {', '.join(missing)}.")
        if account_id is None:
            raise TikTokError("TikTok did not tell the id of the account.")
        return SignIn(account_id, await self.account(account_id, tokens.access).name(), tokens)

    async def renew(self, tokens: Tokens) -> Tokens:
        # After a lost answer there is nothing better to try than the same refresh token.
        fields = {"grant_type": "refresh_token", "refresh_token": tokens.refresh}
        data = await repeat(
            lambda: self._send("tt_user/oauth2/refresh_token/", tokens.refresh, **fields),
            RETRY_DELAYS_S,
            self._sleep,
        )
        return self._tokens(data, tokens)

    async def revoke(self, tokens: Tokens) -> None:
        await self._send("tt_user/oauth2/revoke/", tokens.access, access_token=tokens.access)

    def account(self, account_id: str, access: str) -> "TikTok":
        return TikTok(self._client, access, account_id, sleep=self._sleep)

    async def _send(self, path: str, secret: str, **fields: str) -> dict[str, Any]:
        body = {"client_id": self._client_id, "client_secret": self._secret} | fields
        return await _ask(self._client, "POST", path, self._secret, secret, json=body)


class TikTok:
    """Publishes to one TikTok account. TikTok takes no media ahead of a post: it fetches them after
    the request that publishes, whose answer brings nothing but an id to ask with."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str,
        account_id: str,
        *,
        sleep: Sleep = asyncio.sleep,
    ):
        self._client = client
        self._token = token
        self._account_id = account_id
        self._sleep = sleep

    async def name(self) -> str:
        """What people know the account by."""
        data = await self._read("business/get/", fields=json.dumps(["username", "display_name"]))
        return string(data, "username") or string(data, "display_name") or self._account_id

    async def limits(self) -> Limits:
        data = await self._read("business/video/settings/")
        levels = data.get("privacy_level_options")
        if not isinstance(levels, list):
            raise TikTokError("TikTok did not tell what the account may publish.", temporary=True)
        return Limits(
            privacy=tuple(name for name, level in PRIVACY.items() if level in levels),
            comments=data.get("comment_disabled") is False,
            duet=data.get("duet_disabled") is False,
            stitch=data.get("stitch_disabled") is False,
            max_seconds=count(data, "max_video_post_duration_sec"),
        )

    async def prepare(self, content: Content) -> Prepared:
        """Fits the post to what the account may publish right now, which can be less than when it
        was planned."""
        limits = await repeat(self.limits, RETRY_DELAYS_S, self._sleep)
        options, video = content.tiktok, content.video
        about = {
            "caption": content.text,
            "is_brand_organic": options.own_brand,
            "is_branded_content": options.paid_partnership,
            "disable_comment": not (options.comments and limits.comments),
        }
        if content.ai_generated:
            about["is_ai_generated"] = True
        if video is None:
            if options.privacy not in limits.privacy:
                raise TikTokError(
                    f'The account cannot publish with the privacy "{options.privacy}". TikTok '
                    f"offers {', '.join(limits.privacy) or 'none'}."
                )
            about["privacy_level"] = PRIVACY[options.privacy]
            shown = {"photo_images": [image.jpeg_url for image in content.images]}
            return self._prepared("business/photo/publish/", shown, about)
        if limits.max_seconds is not None and video.seconds > limits.max_seconds:
            raise TikTokError(
                f"The account may publish a video of at most {limits.max_seconds} seconds, and "
                f"this one has {video.seconds:g}."
            )
        about["disable_duet"] = not (options.duet and limits.duet)
        about["disable_stitch"] = not (options.stitch and limits.stitch)
        shown = {"video_url": video.url}
        if options.cover_at is not None:
            about["thumbnail_offset"] = round(options.cover_at * 1000)
        elif video.cover_url:
            shown["custom_thumbnail_url"] = video.cover_url
        return self._prepared("business/video/publish/", shown, about)

    async def publish(self, prepared: Prepared) -> str:
        """The id to ask outcome() with. It is not that of the post."""
        data = await self._send(
            "POST", prepared.path, json=prepared.body, timeout_s=PUBLISH_TIMEOUT_S
        )
        share_id = string(data, "share_id")
        if share_id is None:
            raise TikTokError("TikTok answered without an id.", unclear=True)
        return share_id

    async def outcome(self, share_id: str) -> str | None:
        """The id of a post that is out, or None while TikTok does not tell it, see post_id(). A
        TikTokError says why the post is not out, or that TikTok leaves it open."""
        seen = None
        for delay in (0.0, *POLL_DELAYS_S):
            await self._sleep(delay)
            try:
                data = await self._status(share_id)
            except TikTokError as error:
                if not error.temporary:
                    raise TikTokError(error.message, unclear=True) from None
                logger.info("The status of a post stays unknown: %s", error.message)
                continue
            status = string(data, "status")
            if status != seen:
                logger.info("State of a post at TikTok: %s", status)
                seen = status
            if status == COMPLETE:
                return _id_in(data)
            if status == FAILED:
                reason = string(data, "reason") or "no reason given"
                message = f"TikTok could not publish the post ({scrub(reason, self._token)})"
                detail = MEANINGS.get(reason)
                raise TikTokError(f"{message}: {detail}" if detail else f"{message}.")
        minutes = sum(POLL_DELAYS_S) / 60
        raise TikTokError(
            f"TikTok was still processing the post after {minutes:g} minutes.", unclear=True
        )

    async def post_id(self, share_id: str, delays: Sequence[float] = ()) -> str | None:
        """The id of a post that is out, asked for at once and after every delay. TikTok tells it a
        little later, and only that of a post that everyone may see."""
        for delay in (0.0, *delays):
            await self._sleep(delay)
            try:
                post_id = _id_in(await self._status(share_id))
            except TikTokError as error:
                logger.info("The id of a published post stays unknown: %s", error.message)
                continue
            if post_id is not None:
                return post_id
        return None

    async def permalink(self, published_id: str) -> str | None:
        """The address of a published post, or None: the post is out, so a failure here is none."""
        try:
            post = await repeat(
                lambda: self._post(published_id, "share_url"), RETRY_DELAYS_S, self._sleep
            )
        except TikTokError as error:
            logger.info("The permalink of a published post stays unknown: %s", error.message)
            return None
        address = string(post, "share_url")
        # Everything after the ? only tells TikTok where the address was handed out.
        return None if address is None else address.partition("?")[0]

    async def numbers(self, published_id: str) -> Numbers:
        post = await self._post(published_id, *METRICS.values())
        if not post:
            raise TikTokError("TikTok tells no numbers of this post.")
        return Numbers(**{name: count(post, metric) for name, metric in METRICS.items()})

    def _prepared(self, path: str, shown: dict[str, Any], about: dict[str, Any]) -> Prepared:
        body = {"business_id": self._account_id} | shown | {"post_info": about}
        return Prepared(path, body, settles_later=True)

    async def _status(self, share_id: str) -> dict[str, Any]:
        return await self._read("business/publish/status/", publish_id=share_id)

    async def _post(self, post_id: str, *fields: str) -> dict[str, Any]:
        """What TikTok tells of a post, or nothing if it does not find it among the public ones."""
        data = await self._read(
            "business/video/list/",
            fields=json.dumps(["item_id", *fields]),
            filters=json.dumps({"video_ids": [post_id]}),
        )
        posts = mappings(data.get("videos"))
        return next((post for post in posts if str(post.get("item_id")) == post_id), {})

    async def _read(self, path: str, **query: str) -> dict[str, Any]:
        return await self._send("GET", path, params={"business_id": self._account_id} | query)

    async def _send(self, method: str, path: str, **content: Any) -> dict[str, Any]:
        headers = {"Access-Token": self._token}
        return await _ask(self._client, method, path, self._token, headers=headers, **content)


def _id_in(data: dict[str, Any]) -> str | None:
    ids = data.get("post_ids")
    return str(ids[0]) if isinstance(ids, list) and ids else None

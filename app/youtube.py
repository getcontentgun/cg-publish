"""YouTube: the consent of the owner of a channel at Google, and the YouTube Data API. YouTube takes
a video as a file, in parts, and shows it as soon as it has the last one."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urlencode

import httpx

from app import channel, files
from app.answers import count, mapping, mappings, string
from app.channel import (
    CONNECT_AGAIN,
    ChannelError,
    Content,
    NoAccount,
    NotAgreed,
    Numbers,
    Prepared,
    Result,
    SignIn,
    Sleep,
    Tokens,
    first_line,
    repeat,
    scrub,
    send,
)
from app.errors import as_sentence

logger = logging.getLogger(__name__)

CONSENT_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_URL = "https://oauth2.googleapis.com"
API_URL = "https://www.googleapis.com/youtube/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3"
WATCH_URL = "https://www.youtube.com/watch?v="
# Nothing reads the second one yet. It names the shares of a video, and asking for it later would
# mean that every channel has to be connected again.
SCOPES = (
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)
TIMEOUT_S = 30.0
UPLOAD_TIMEOUT_S = 120.0
COMMENT_TIMEOUT_S = 120.0
RETRY_DELAYS_S = (2.0, 10.0, 30.0)
CONFIRM_DELAYS_S = (5.0, 10.0, 15.0, 30.0)
# Half an hour in all.
POLL_DELAYS_S = (5.0, 10.0, 15.0, 30.0, *(60.0,) * 29)
SESSIONS = 3
# YouTube takes parts in multiples of this, and each as long as the others but for the last one.
GRAIN = 256 * 1024
MOST_GRAINS = 32

RESUME = 308
RECEIVED = re.compile(r"bytes=0-([0-9]+)")
GONE = (404, 410)
REFUSED = (400, 403)
METRICS = {"views": "viewCount", "likes": "likeCount", "comments": "commentCount"}
VIDEO_LIST = "youtube#videoListResponse"
IDS_PER_REQUEST = 50
PROCESSED = "processed"
BROKEN = ("deleted", "failed", "rejected")
NO_CONSENT = f"The consent is no longer valid. {CONNECT_AGAIN}"
NO_CHANNEL = "The Google account has no YouTube channel."
DAILY_LIMIT = "PerDayPerProject"
QUOTA = "quotaExceeded"
# What a reason of YouTube means for the one who posts.
MEANINGS = {
    QUOTA: "ContentGun has reached its limit at YouTube for today.",
    "authenticatedUserAccountClosed": "The account is closed.",
    "authenticatedUserAccountSuspended": "YouTube has suspended the account.",
    "invalid_grant": NO_CONSENT,
    "invalid_rapt": (
        f"A rule of the account's Google Workspace has ended the consent. {CONNECT_AGAIN}"
    ),
    "uploadLimitExceeded": "The channel has uploaded as many videos as it may for today.",
    "youtubeSignupRequired": NO_CHANNEL,
}
# The reasons after which nothing works until the owner agrees again.
ENDED = (
    "authenticatedUserAccountClosed",
    "authenticatedUserAccountSuspended",
    "invalid_grant",
    "invalid_rapt",
)
# Why a video does not come out, which YouTube names in a word only.
FAILURES = {
    "claim": "Somebody else claims rights to the content.",
    "codec": "YouTube cannot read the format of the video.",
    "conversion": "YouTube cannot convert the video.",
    "copyright": "The video violates a copyright.",
    "duplicate": "The channel has this video already.",
    "emptyFile": "The file of the video is empty.",
    "inappropriate": "YouTube takes the content for inappropriate.",
    "invalidFile": "YouTube cannot read the file of the video.",
    "legal": "YouTube has legal reasons against the video.",
    "length": "The video is longer than the channel may upload.",
    "termsOfUse": "The video violates YouTube's terms of use.",
    "tooSmall": "The file of the video is too small.",
    "trademark": "The video violates a trademark.",
    "uploadAborted": "The upload broke off.",
    "uploaderAccountClosed": "The account is closed.",
    "uploaderAccountSuspended": "YouTube has suspended the account.",
}


class YouTubeError(ChannelError):
    """A request to Google that failed, with the status and the reason of the answer."""

    def __init__(
        self, message: str, *, status: int | None = None, reason: str | None = None, **kinds: bool
    ) -> None:
        super().__init__(message, **kinds)
        self.status = status
        self.reason = reason


class ConsentEnded(YouTubeError):
    """The consent of the owner does not count any more, or the account is gone."""


def _body(response: httpx.Response) -> dict[str, Any]:
    try:
        return mapping(response.json())
    except ValueError:
        return {}


def _failure(response: httpx.Response, *secrets: str) -> YouTubeError:
    body, status = _body(response), response.status_code
    error = body.get("error")
    if isinstance(error, str):
        # Only the address for tokens answers this way, which is that of OAuth.
        reason, said = string(body, "error_subtype") or error, string(body, "error_description")
    else:
        details = mapping(error)
        reason = string(next(iter(mappings(details.get("errors"))), {}), "reason")
        said = string(details, "message")
    said = said or ""
    if DAILY_LIMIT in said:
        # Its reason is that of too many requests at once, which would be worth another try.
        reason = QUOTA
    unclear = status >= 500
    busy = reason != QUOTA and (status == 429 or reason == "rateLimitExceeded")
    detail = MEANINGS.get(reason) or (NO_CONSENT if status == 401 else scrub(said, *secrets))
    named = ", ".join(filter(None, (f"HTTP {status}", reason)))
    message = f"YouTube {'failed' if unclear else 'rejected the request'} ({named})"
    kind = ConsentEnded if reason in ENDED else YouTubeError
    return kind(
        f"{message}: {as_sentence(detail)}" if detail else f"{message}.",
        status=status,
        reason=reason,
        temporary=unclear or busy,
        unclear=unclear,
    )


async def _ask(
    client: httpx.AsyncClient,
    method: str,
    address: str,
    *secrets: str,
    timeout_s: float = TIMEOUT_S,
    **content: Any,
) -> httpx.Response:
    response = await send(
        client,
        method,
        address,
        to="YouTube",
        failure=YouTubeError,
        timeout_s=timeout_s,
        **content,
    )
    if response.is_success or response.status_code == RESUME:
        return response
    raise _failure(response, *secrets)


class App(channel.App):
    platform = "YouTube"
    failure = YouTubeError

    def consent_url(self, state: str) -> str:
        query = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_url,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
            # Without these two there is no refresh token for an account that has agreed before.
            "access_type": "offline",
            "prompt": "consent select_account",
        }
        return f"{CONSENT_URL}?{urlencode(query)}"

    async def sign_in(self, code: str) -> SignIn:
        body = await self._send(
            code, grant_type="authorization_code", code=code, redirect_uri=self._redirect_url
        )
        tokens, agreed = self._tokens(body), str(body.get("scope")).split()
        missing = [scope.rpartition("/")[2] for scope in SCOPES if scope not in agreed]
        if missing:
            raise NotAgreed(f"The consent lacks {', '.join(missing)}.")
        if tokens.refresh is None:
            raise YouTubeError("Google answered without a refresh token.")
        channel_id, name = await self.account("", tokens.access).channel()
        return SignIn(channel_id, name, tokens)

    async def renew(self, tokens: Tokens) -> Tokens:
        fields = {"grant_type": "refresh_token", "refresh_token": tokens.refresh}
        body = await repeat(
            lambda: self._send(tokens.refresh, **fields), RETRY_DELAYS_S, self._sleep
        )
        return self._tokens(body, tokens)

    async def revoke(self, tokens: Tokens) -> None:
        token = tokens.refresh or tokens.access
        await _ask(self._client, "POST", f"{OAUTH_URL}/revoke", token, data={"token": token})

    def account(self, account_id: str, access: str) -> "YouTube":
        return YouTube(self._client, access, account_id, sleep=self._sleep)

    async def _send(self, secret: str, **fields: str) -> dict[str, Any]:
        form = {"client_id": self._client_id, "client_secret": self._secret} | fields
        address = f"{OAUTH_URL}/token"
        return _body(await _ask(self._client, "POST", address, self._secret, secret, data=form))


def parts_of(size: int) -> tuple[int, int]:
    """How long the parts of a video are, and where the last one starts. That one is kept short,
    because the request with it publishes."""
    grains = (size - 1) // GRAIN
    chosen = max(grains, 1)
    if grains > MOST_GRAINS:
        chosen = min(range(MOST_GRAINS, MOST_GRAINS // 2, -1), key=lambda most: grains % most)
    part = chosen * GRAIN
    return part, (size - 1) // part * part


@dataclass(frozen=True)
class Progress:
    """How many bytes of a video YouTube has, and the id of the video once it has them all."""

    received: int
    video_id: str | None = None


@dataclass
class Upload:
    """The way of a video to YouTube up to its last part, through one session. received is what
    YouTube says that it has. Of a part whose answer was lost it can have all, some or nothing, so
    then it is None until YouTube is asked."""

    put: Callable[..., Awaitable[Progress]]
    read: Callable[[int, int], Awaitable[bytes]]
    part: int
    last: int
    received: int | None = 0

    async def advance(self) -> None:
        """Sends one more part. It may run again after a failure."""
        if self.received is None:
            self.received = (await self.put()).received
        first = self.received
        if first >= self.last:
            return
        end = min((first // self.part + 1) * self.part, self.last)
        data = await self.read(first, end - 1)
        self.received = None
        self.received = (await self.put(data, first)).received
        if self.received <= first:
            raise YouTubeError("YouTube did not take a part of the video.", temporary=True)


class YouTube:
    """Publishes to one YouTube channel. prepare() uploads a video but for its last part, and until
    that one arrives nothing of it is on the channel. So the last part is what publishes."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str,
        channel_id: str,
        *,
        sleep: Sleep = asyncio.sleep,
    ):
        self._client = client
        self._token = token
        self._channel_id = channel_id
        self._sleep = sleep

    async def channel(self) -> tuple[str, str]:
        """The id and the name of the channel that the owner has chosen with the consent."""
        try:
            response = await self._send(
                "GET", f"{API_URL}/channels", params={"part": "snippet", "mine": "true"}
            )
        except YouTubeError as error:
            if error.reason == "youtubeSignupRequired":
                raise NoAccount(NO_CHANNEL) from None
            raise
        found = next(iter(mappings(_body(response).get("items"))), {})
        channel_id = string(found, "id")
        if channel_id is None:
            raise NoAccount(NO_CHANNEL)
        return channel_id, string(mapping(found.get("snippet")), "title") or channel_id

    async def prepare(self, content: Content) -> Prepared:
        url, options = content.video.url, content.youtube
        video = {
            "snippet": {
                "title": options.title or first_line(content.text),
                "description": content.text,
            },
            "status": {
                "privacyStatus": options.privacy,
                "selfDeclaredMadeForKids": options.made_for_kids,
                "containsSyntheticMedia": content.ai_generated,
            },
        }
        size = await self._repeat(lambda: files.size_of(self._client, url))
        read = partial(files.read_part, self._client, url)
        session = await self._upload(video, size, read)
        _, last = parts_of(size)
        rest = await self._repeat(lambda: read(last, size - 1))
        body = {"size": size, "data": rest, "first": last}
        return Prepared(session, body, settles_later=True)

    async def publish(self, prepared: Prepared) -> str:
        """The id of the video, to ask outcome() with. When the answer is lost, the session still
        tells what became of the last part."""
        session = prepared.path
        try:
            progress = await self._put(session, **prepared.body)
        except YouTubeError as error:
            if not error.unclear:
                raise
            logger.info("The answer about a video was lost: %s", error.message)
        else:
            if progress.video_id is not None:
                return progress.video_id
        return await self._video_of(session, prepared.body["size"])

    async def outcome(self, video_id: str) -> str:
        """The id of a video that YouTube is done with. A YouTubeError says why the video does not
        come out, or that YouTube leaves it open."""
        seen = None
        for delay in (0.0, *POLL_DELAYS_S):
            await self._sleep(delay)
            try:
                video = await self._video(video_id, "status,processingDetails")
            except YouTubeError as error:
                if not error.temporary:
                    raise YouTubeError(error.message, unclear=True) from None
                logger.info("The status of a video stays unknown: %s", error.message)
                continue
            status, details = mapping(video.get("status")), mapping(video.get("processingDetails"))
            uploaded, processing = status.get("uploadStatus"), details.get("processingStatus")
            if (uploaded, processing) != seen:
                logger.info("State of a video at YouTube: %s, %s", uploaded, processing)
                seen = (uploaded, processing)
            if uploaded in BROKEN or processing == "failed":
                raise self._broken(status, details)
            if uploaded == PROCESSED:
                return video_id
        minutes = sum(POLL_DELAYS_S) / 60
        raise YouTubeError(
            f"YouTube was still processing the video after {minutes:g} minutes.", unclear=True
        )

    async def permalink(self, published_id: str) -> str:
        return f"{WATCH_URL}{published_id}"

    async def cover(self, video_id: str, url: str) -> None:
        """Gives a video its cover. That of a short gets lost if it comes before YouTube is done
        with the video."""
        picture = await self._repeat(lambda: files.read(self._client, url))
        request = {
            "params": {"videoId": video_id},
            "headers": {"Content-Type": "image/png"},
            "content": picture,
        }
        try:
            await self._repeat(
                lambda: self._send("POST", f"{UPLOAD_URL}/thumbnails/set", **request)
            )
        except YouTubeError as error:
            if error.reason != "forbidden":
                raise
            raise YouTubeError(
                "YouTube did not take the cover. It takes one only from a channel whose phone "
                "number is confirmed."
            ) from None

    async def comment(self, published_id: str, text: str) -> None:
        thread = {
            "channelId": self._channel_id,
            "videoId": published_id,
            "topLevelComment": {"snippet": {"textOriginal": text}},
        }
        await self._send(
            "POST",
            f"{API_URL}/commentThreads",
            params={"part": "snippet"},
            json={"snippet": thread},
            timeout_s=COMMENT_TIMEOUT_S,
        )

    async def numbers(self, published_id: str) -> Numbers:
        video = await self._video(published_id, "statistics")
        if not video:
            raise YouTubeError("YouTube does not find the video any more.")
        counted = mapping(video.get("statistics"))
        return Numbers(**{name: count(counted, metric) for name, metric in METRICS.items()})

    async def existing(self, video_ids: Sequence[str]) -> set[str]:
        """Which of these videos YouTube still has. It leaves out the others without a word, so an
        answer counts only if it is a list of videos beyond doubt."""
        found = set()
        for start in range(0, len(video_ids), IDS_PER_REQUEST):
            asked = ",".join(video_ids[start : start + IDS_PER_REQUEST])
            response = await self._send(
                "GET", f"{API_URL}/videos", params={"part": "id", "id": asked}
            )
            body = _body(response)
            if body.get("kind") != VIDEO_LIST:
                raise YouTubeError("YouTube did not answer with a list of videos.")
            found.update(string(video, "id") for video in mappings(body.get("items")))
        return found

    async def _upload(
        self, video: dict[str, Any], size: int, read: Callable[[int, int], Awaitable[bytes]]
    ) -> str:
        """The address of an upload session that lacks nothing but the last part. In place of one
        that YouTube has given up, a new one starts at the beginning."""
        sessions = SESSIONS
        while True:
            sessions -= 1
            session = await self._repeat(lambda: self._new_session(video, size))
            upload = Upload(partial(self._put, session, size), read, *parts_of(size))
            try:
                while upload.received < upload.last:
                    await self._repeat(upload.advance)
                return session
            except YouTubeError as error:
                if error.status not in GONE or not sessions:
                    raise
                logger.info("YouTube has given up an upload. It starts again.")

    async def _new_session(self, video: dict[str, Any], size: int) -> str:
        response = await self._send(
            "POST",
            f"{UPLOAD_URL}/videos",
            params={"uploadType": "resumable", "part": ",".join(video)},
            headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"},
            json=video,
        )
        session = response.headers.get("Location")
        if not session:
            raise YouTubeError("YouTube did not open an upload.", temporary=True)
        return session

    async def _put(self, session: str, size: int, data: bytes = b"", first: int = 0) -> Progress:
        """Sends a part of a video. Without one it only asks how far the upload is."""
        part = f"{first}-{first + len(data) - 1}" if data else "*"
        response = await self._send(
            "PUT",
            session,
            headers={"Content-Range": f"bytes {part}/{size}", "Content-Type": "video/mp4"},
            content=data,
            timeout_s=UPLOAD_TIMEOUT_S if data else TIMEOUT_S,
        )
        if response.status_code == RESUME:
            told = RECEIVED.fullmatch(response.headers.get("Range", ""))
            return Progress(0 if told is None else int(told[1]) + 1)
        video_id = string(_body(response), "id")
        if video_id is None:
            raise YouTubeError("YouTube answered without the id of the video.", unclear=True)
        return Progress(size, video_id)

    async def _video_of(self, session: str, size: int) -> str:
        """The id of the video that came out of a session. One that has got the last part repeats
        its answer to it, be it a refusal."""
        for delay in CONFIRM_DELAYS_S:
            await self._sleep(delay)
            try:
                progress = await self._put(session, size)
            except YouTubeError as error:
                if error.status in REFUSED:
                    raise
                logger.info("The state of an upload stays unknown: %s", error.message)
                continue
            if progress.video_id is not None:
                return progress.video_id
        raise YouTubeError("YouTube did not say whether it has the whole video.", unclear=True)

    async def _video(self, video_id: str, parts: str) -> dict[str, Any]:
        """What YouTube tells of a video, or nothing if it does not find it."""
        query = {"part": parts, "id": video_id}
        response = await self._send("GET", f"{API_URL}/videos", params=query)
        return next(iter(mappings(_body(response).get("items"))), {})

    def _broken(self, status: dict[str, Any], details: dict[str, Any]) -> YouTubeError:
        reason = (
            string(status, "rejectionReason")
            or string(status, "failureReason")
            or string(details, "processingFailureReason")
            or "no reason given"
        )
        message = f"YouTube does not show the video ({scrub(reason, self._token)})"
        detail = FAILURES.get(reason)
        return YouTubeError(f"{message}: {detail}" if detail else f"{message}.")

    async def _send(
        self, method: str, address: str, *, headers: dict[str, str] | None = None, **content: Any
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token}"} | (headers or {})
        return await _ask(self._client, method, address, self._token, headers=headers, **content)

    async def _repeat(self, attempt: Callable[[], Awaitable[Result]]) -> Result:
        return await repeat(attempt, RETRY_DELAYS_S, self._sleep)

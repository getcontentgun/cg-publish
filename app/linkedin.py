"""LinkedIn: the consent of a member, and posts on their profile. LinkedIn takes every medium as a
file, a video in parts."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from app import channel, files
from app.answers import count, mapping, mappings, string
from app.channel import (
    CONNECT_AGAIN,
    ChannelError,
    Content,
    NotAgreed,
    Numbers,
    Prepared,
    Result,
    SignIn,
    Sleep,
    Tokens,
    Video,
    first_line,
    repeat,
    scrub,
    send,
)
from app.errors import as_sentence

logger = logging.getLogger(__name__)

CONSENT_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
MEMBER_URL = "https://api.linkedin.com/v2/userinfo"
API_URL = "https://api.linkedin.com/rest"
COMMENTS_URL = "https://api.linkedin.com/v2/socialActions"
WEB_URL = "https://www.linkedin.com/feed/update"
SCOPES = ("openid", "profile", "w_member_social")
TIMEOUT_S = 30.0
UPLOAD_TIMEOUT_S = 120.0
PUBLISH_TIMEOUT_S = 120.0
RETRY_DELAYS_S = (2.0, 10.0, 30.0)
# Half an hour in all. A member has 150 requests a day, so it does not ask more often than this.
POLL_DELAYS_S = (5.0, 10.0, 15.0, 30.0, *(60.0,) * 29)
COMMENT_DELAYS_S = (5.0, 15.0, 30.0)
# LinkedIn refuses a post with an image or a document that it is not done with, and does not tell a
# member how far it is.
PAUSE_S = 20.0
MAX_TITLE_CHARS = 100

AVAILABLE = "AVAILABLE"
FAILED = "PROCESSING_FAILED"
POST_UNKNOWN = "Unable to obtain activity"
MEANINGS = {
    401: f"The consent is no longer valid. {CONNECT_AGAIN}",
    426: "LinkedIn no longer has the version of its API that LINKEDIN_API_VERSION names.",
}
HASHTAG = re.compile(r"(?<![\w&/#])#(\w*[^\W\d_]\w*)")
RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")


class LinkedInError(ChannelError):
    """A request to LinkedIn that failed."""


def _body(response: httpx.Response) -> dict[str, Any]:
    try:
        return mapping(response.json())
    except ValueError:
        return {}


def _told(body: dict[str, Any], name: str) -> str:
    value = string(body, name)
    if value is None:
        raise LinkedInError(f'LinkedIn answered without "{name}".')
    return value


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
        to="LinkedIn",
        failure=LinkedInError,
        timeout_s=timeout_s,
        **content,
    )
    if response.is_success:
        return response
    body, status = _body(response), response.status_code
    # The address for tokens answers in the shape of OAuth.
    said = string(body, "message") or string(body, "error_description") or ""
    detail = MEANINGS.get(status) or scrub(said, *secrets)
    message = f"LinkedIn {'failed' if status >= 500 else 'rejected the request'} (HTTP {status})"
    raise LinkedInError(
        f"{message}: {as_sentence(detail)}" if detail else f"{message}.",
        temporary=status >= 500 or status == 429,
        unclear=status >= 500,
    )


class App(channel.App):
    platform = "LinkedIn"
    failure = LinkedInError

    def __init__(self, client: httpx.AsyncClient, *, version: str, **settings: Any):
        super().__init__(client, **settings)
        self._version = version

    def consent_url(self, state: str) -> str:
        query = {
            "response_type": "code",
            "client_id": self._client_id,
            "redirect_uri": self._redirect_url,
            "state": state,
            "scope": " ".join(SCOPES),
        }
        return f"{CONSENT_URL}?{urlencode(query)}"

    async def sign_in(self, code: str) -> SignIn:
        body = await self._send(
            code, grant_type="authorization_code", code=code, redirect_uri=self._redirect_url
        )
        tokens, agreed = self._tokens(body), re.split(r"[ ,]+", str(body.get("scope")))
        missing = [scope for scope in SCOPES if scope not in agreed]
        if missing:
            raise NotAgreed(f"The consent lacks {', '.join(missing)}.")
        headers = {"Authorization": f"Bearer {tokens.access}"}
        member = _body(await _ask(self._client, "GET", MEMBER_URL, tokens.access, headers=headers))
        member_id = _told(member, "sub")
        return SignIn(member_id, string(member, "name") or member_id, tokens)

    async def renew(self, tokens: Tokens) -> Tokens:
        """LinkedIn gives a refresh token to a few partners only. Without one, the owner of the
        account agrees again."""
        fields = {"grant_type": "refresh_token", "refresh_token": tokens.refresh}
        body = await repeat(
            lambda: self._send(tokens.refresh, **fields), RETRY_DELAYS_S, self._sleep
        )
        return self._tokens(body, tokens)

    async def revoke(self, tokens: Tokens) -> None:
        raise LinkedInError("LinkedIn lets members do that in the settings of their account only.")

    def account(self, account_id: str, access: str) -> "LinkedIn":
        return LinkedIn(self._client, access, account_id, version=self._version, sleep=self._sleep)

    async def _send(self, secret: str, **fields: str) -> dict[str, Any]:
        form = {"client_id": self._client_id, "client_secret": self._secret} | fields
        return _body(await _ask(self._client, "POST", TOKEN_URL, self._secret, secret, data=form))


class LinkedIn:
    """Publishes to the profile of one member. prepare() uploads the media, which nobody sees
    without a post. LinkedIn has nothing to ask for when the answer about a post is lost."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str,
        member_id: str,
        *,
        version: str,
        sleep: Sleep = asyncio.sleep,
    ):
        self._client = client
        self._token = token
        self._author = f"urn:li:person:{member_id}"
        self._version = version
        self._sleep = sleep

    async def prepare(self, content: Content) -> Prepared:
        if content.video is not None:
            media = {"id": await self._video(content.video)}
        elif content.document_url:
            title = first_line(content.text)[:MAX_TITLE_CHARS].strip()
            media = {"id": await self._file("document", content.document_url), "title": title}
        else:
            image = content.images[0]
            media = {"id": await self._file("image", image.url)}
            if image.alt_text:
                media["altText"] = image.alt_text
        post = {
            "author": self._author,
            "commentary": as_little_text(content.text),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "content": {"media": media},
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        return Prepared("posts", post)

    async def publish(self, prepared: Prepared) -> str | None:
        response = await self._send(
            "POST", prepared.path, json=prepared.body, timeout_s=PUBLISH_TIMEOUT_S
        )
        return response.headers.get("x-restli-id")

    async def permalink(self, published_id: str) -> str:
        return f"{WEB_URL}/{published_id}/"

    async def comment(self, published_id: str, text: str) -> None:
        """Comments on a post as its author, at LinkedIn's older address without a version. The one
        under /rest wants a permission that LinkedIn gives only after a review. Right after the post
        went out, LinkedIn can refuse the comment because it does not know the post yet. That
        refusal alone is worth another try."""
        address = f"{COMMENTS_URL}/{quote(published_id, safe='')}/comments"
        comment = {"actor": self._author, "object": published_id, "message": {"text": text}}
        for delay in (*COMMENT_DELAYS_S, None):
            try:
                await self._request("POST", address, json=comment, timeout_s=PUBLISH_TIMEOUT_S)
                return
            except LinkedInError as error:
                if delay is None or error.unclear or POST_UNKNOWN not in error.message:
                    raise
            await self._sleep(delay)

    async def numbers(self, published_id: str) -> Numbers:
        raise LinkedInError("LinkedIn tells no numbers of the posts on a profile.")

    async def _file(self, kind: str, url: str) -> str:
        """The id of an image or a document that LinkedIn has got."""
        data = await self._repeat(lambda: files.read(self._client, url))
        upload = await self._begin(kind)
        file_id, address = _told(upload, kind), _told(upload, "uploadUrl")
        await self._repeat(lambda: self._put(address, data))
        await self._sleep(PAUSE_S)
        return file_id

    async def _video(self, video: Video) -> str:
        """The id of a video that LinkedIn is done with."""
        size = await self._repeat(lambda: files.size_of(self._client, video.url))
        upload = await self._begin(
            "video",
            fileSizeBytes=size,
            uploadCaptions=False,
            uploadThumbnail=bool(video.cover_url),
        )
        video_id, part_ids = _told(upload, "video"), []
        for place in mappings(upload.get("uploadInstructions")):
            part = partial(self._send_part, video.url, size, place)
            part_ids.append(await self._repeat(part))
        if video.cover_url:
            await self._send_cover(video.cover_url, _told(upload, "thumbnailUploadUrl"))
        done = {
            "video": video_id,
            "uploadToken": upload.get("uploadToken") or "",
            "uploadedPartIds": part_ids,
        }
        await self._act("videos", "finalizeUpload", done)
        await self._wait_for(video_id)
        return video_id

    async def _send_part(self, url: str, size: int, place: dict[str, Any]) -> str:
        """Brings a part of a video to the place that LinkedIn has named for it. What comes back is
        the id of the part."""
        first, last = count(place, "firstByte"), count(place, "lastByte")
        if first is None or last is None:
            raise LinkedInError("LinkedIn did not say how to cut the video.")
        # The last part is named in full as well, although the video ends before it does.
        data = await files.read_part(self._client, url, first, min(last, size - 1))
        part_id = (await self._put(_told(place, "uploadUrl"), data)).headers.get("etag")
        if not part_id:
            raise LinkedInError("LinkedIn did not confirm a part of the video.", temporary=True)
        return part_id

    async def _send_cover(self, url: str, address: str) -> None:
        picture = await self._repeat(lambda: files.read(self._client, url))
        family = {"media-type-family": "STILLIMAGE"}
        await self._repeat(lambda: self._put(address, picture, family))

    async def _wait_for(self, video_id: str) -> None:
        """Until LinkedIn is done with a video. It can also fail to tell how far it is while it is
        not."""
        seen = None
        for delay in POLL_DELAYS_S:
            await self._sleep(delay)
            try:
                video = _body(await self._send("GET", f"videos/{quote(video_id, safe='')}"))
            except LinkedInError as error:
                logger.info("The status of a video stays unknown: %s", error.message)
                continue
            status = video.get("status")
            if status != seen:
                logger.info("State of a video at LinkedIn: %s", status)
                seen = status
            if status == AVAILABLE:
                return
            if status == FAILED:
                reason = scrub(string(video, "processingFailureReason") or "", self._token)
                message = "LinkedIn could not process the video"
                raise LinkedInError(as_sentence(f"{message}: {reason}" if reason else message))
        minutes = sum(POLL_DELAYS_S) / 60
        raise LinkedInError(f"LinkedIn was still processing the video after {minutes:g} minutes.")

    async def _begin(self, kind: str, **about: Any) -> dict[str, Any]:
        """Where a file of a kind goes, and the id that it gets."""
        return await self._act(f"{kind}s", "initializeUpload", {"owner": self._author} | about)

    async def _act(self, path: str, action: str, request: dict[str, Any]) -> dict[str, Any]:
        query, body = {"action": action}, {f"{action}Request": request}
        response = await self._repeat(lambda: self._send("POST", path, params=query, json=body))
        return mapping(_body(response).get("value"))

    async def _put(
        self, address: str, data: bytes, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        given = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/octet-stream",
        }
        return await _ask(
            self._client,
            "PUT",
            address,
            self._token,
            headers=given | (headers or {}),
            content=data,
            timeout_s=UPLOAD_TIMEOUT_S,
        )

    async def _send(self, method: str, path: str, **content: Any) -> httpx.Response:
        version = {"Linkedin-Version": self._version}
        return await self._request(method, f"{API_URL}/{path}", version, **content)

    async def _request(
        self, method: str, address: str, headers: dict[str, str] | None = None, **content: Any
    ) -> httpx.Response:
        given = {
            "Authorization": f"Bearer {self._token}",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        return await _ask(
            self._client,
            method,
            address,
            self._token,
            headers=given | (headers or {}),
            **content,
        )

    async def _repeat(self, attempt: Callable[[], Awaitable[Result]]) -> Result:
        return await repeat(attempt, RETRY_DELAYS_S, self._sleep)


def as_little_text(text: str) -> str:
    """A text as LinkedIn wants it for a post. Some characters mean something there, so they are
    escaped, and with them the # of a hashtag, which is therefore written out."""
    parts, done = [], 0
    for tag in HASHTAG.finditer(text):
        parts.append(_escaped(text[done : tag.start()]))
        parts.append(f"{{hashtag|\\#|{_escaped(tag[1])}}}")
        done = tag.end()
    return "".join([*parts, _escaped(text[done:])])


def _escaped(text: str) -> str:
    return RESERVED.sub(r"\\\1", text)

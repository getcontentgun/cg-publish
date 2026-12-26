"""What the channels have in common: what a post shows, what is left of it once it is prepared,
requests that tell how they failed, and the apps to which the owner of an account gives the consent.
Each platform has a module of its own next to this one."""

import asyncio
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx

from app.answers import count, string
from app.times import Clock

logger = logging.getLogger(__name__)
# httpx logs every URL on INFO. Should a token ever get into one, it must not reach the log.
logging.getLogger("httpx").setLevel(logging.WARNING)

CONNECT_TIMEOUT_S = 10.0
ERROR_DETAIL_CHARS = 400
URL = re.compile(r"https?://\S+")
REDACTED = "[redacted]"
CONNECT_AGAIN = "Connect the account again."

PUBLIC = "public"
PRIVATE = "private"

Result = TypeVar("Result")
Sleep = Callable[[float], Awaitable[None]]


class ChannelError(Exception):
    """A request to a platform that failed, told in a full sentence without a token and without a
    URL. temporary: another attempt may work. unclear: the platform may have done what was asked all
    the same."""

    def __init__(self, message: str, *, temporary: bool = False, unclear: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.temporary = temporary
        self.unclear = unclear


class NotAgreed(ChannelError):
    """The owner of an account did not agree to all that the service needs."""


class NoAccount(ChannelError):
    """Whoever agreed has nothing on the platform that a post can go to."""


@dataclass(frozen=True)
class Image:
    """A PNG. jpeg_url is the same picture for a platform that takes no PNG."""

    url: str
    alt_text: str = ""
    jpeg_url: str = ""


@dataclass(frozen=True)
class Video:
    url: str
    cover_url: str = ""
    seconds: float = 0.0


@dataclass(frozen=True)
class TikTokOptions:
    """What a post decides for TikTok alone. cover_at is the second of the video whose picture
    becomes the cover, in place of the cover that the post brings."""

    privacy: str = PUBLIC
    comments: bool = True
    duet: bool = True
    stitch: bool = True
    own_brand: bool = False
    paid_partnership: bool = False
    cover_at: float | None = None


@dataclass(frozen=True)
class YouTubeOptions:
    """What a post decides for YouTube alone. Without a title, the first line of the text is it."""

    title: str = ""
    privacy: str = PUBLIC
    made_for_kids: bool = False

    @property
    def takes_comments(self) -> bool:
        return self.privacy != PRIVATE and not self.made_for_kids


@dataclass(frozen=True)
class Content:
    """What a post shows, for every channel: images, or in their place a video or a PDF. What is
    empty is not sent, and each channel leaves out what it has no field for."""

    text: str
    images: tuple[Image, ...] = ()
    video: Video | None = None
    document_url: str = ""
    ai_generated: bool = False
    collaborators: Sequence[str] = ()
    place_id: str = ""
    tiktok: TikTokOptions | None = None
    youtube: YouTubeOptions | None = None


@dataclass(frozen=True)
class Prepared:
    """A post of which everything is done that may be repeated. What is left is this one request,
    and it is the one that publishes. With settles_later, the platform still works on the post after
    it, and outcome() tells what became of it. It asks with container_id, or without one with the id
    that publish() has brought back."""

    path: str
    body: dict[str, Any]
    container_id: str | None = None
    settles_later: bool = False


@dataclass(frozen=True)
class Numbers:
    """What a platform counts for a published post. None: it names no number, which can mean 0."""

    views: int | None = None
    reach: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None


@dataclass(frozen=True)
class Tokens:
    """What lets the service act for an account whose owner has agreed to it, and until when, in
    Unix seconds. Not every platform gives a refresh token, or says how long it lasts."""

    access: str
    access_until: int
    refresh: str | None = None
    refresh_until: int | None = None


@dataclass(frozen=True)
class SignIn:
    """An account whose owner has just agreed."""

    account_id: str
    name: str
    tokens: Tokens


class App(ABC):
    """ContentGun's app at a platform whose accounts are connected in the browser. The owner of an
    account agrees there that the app may publish, and that is worth tokens."""

    platform: str
    failure: type[ChannelError]

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        client_id: str,
        secret: str,
        redirect_url: str,
        clock: Clock = time.time,
        sleep: Sleep = asyncio.sleep,
    ):
        self._client = client
        self._client_id = client_id
        self._secret = secret
        self._redirect_url = redirect_url
        self._clock = clock
        self._sleep = sleep

    @abstractmethod
    def consent_url(self, state: str) -> str:
        """The page of the platform on which the owner of an account agrees."""

    @abstractmethod
    async def sign_in(self, code: str) -> SignIn:
        """The account whose owner has agreed, by the code that they came back with. It works
        once."""

    @abstractmethod
    async def renew(self, tokens: Tokens) -> Tokens:
        """New tokens in place of the ones that an account has, which may not work any more
        afterwards. So what comes back has to be stored."""

    @abstractmethod
    async def revoke(self, tokens: Tokens) -> None:
        """Ends the consent at the platform as well."""

    @abstractmethod
    def account(self, account_id: str, access: str) -> Any:
        """The account that an access token belongs to."""

    def _tokens(self, body: dict[str, Any], before: Tokens | None = None) -> Tokens:
        """The tokens of an answer. What it does not name stays as it was before."""
        access, lasts = string(body, "access_token"), count(body, "expires_in")
        if access is None or lasts is None:
            raise self.failure(f"{self.platform} answered without the tokens of the account.")
        refresh, now = string(body, "refresh_token"), int(self._clock())
        refresh_lasts = count(body, "refresh_token_expires_in")
        until = None if refresh_lasts is None else now + refresh_lasts
        if before is not None:
            refresh = refresh or before.refresh
            until = before.refresh_until if until is None else until
        return Tokens(access, now + lasts, refresh, until)


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """For every platform whose accounts are connected in the browser. Meta has a client of its
    own."""
    return httpx.AsyncClient(transport=transport, trust_env=False)


async def send(
    client: httpx.AsyncClient,
    method: str,
    address: str,
    *,
    to: str,
    failure: type[ChannelError],
    timeout_s: float,
    **content: Any,
) -> httpx.Response:
    """The answer to one request. A connection that fails is told by whether the platform may have
    got the request all the same."""
    timeout = httpx.Timeout(timeout_s, connect=CONNECT_TIMEOUT_S)
    try:
        return await client.request(method, address, timeout=timeout, **content)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise failure(f"{to} could not be reached.", temporary=True) from None
    except httpx.TimeoutException:
        raise failure(f"{to} did not answer in time.", temporary=True, unclear=True) from None
    except httpx.RequestError:
        raise failure(f"The connection to {to} broke off.", temporary=True, unclear=True) from None


async def repeat(
    attempt: Callable[[], Awaitable[Result]], delays: Iterable[float], sleep: Sleep
) -> Result:
    """What attempt() returns, tried again after a temporary failure."""
    for delay in delays:
        try:
            return await attempt()
        except ChannelError as error:
            if not error.temporary:
                raise
            logger.info("Trying again in %g seconds: %s", delay, error.message)
            await sleep(delay)
    return await attempt()


def scrub(text: str, *secrets: str) -> str:
    """What a platform says, on one line. It can quote a token in full, and the URL of a medium it
    could not fetch."""
    for secret in filter(None, secrets):
        text = text.replace(secret, REDACTED)
    return URL.sub(REDACTED, " ".join(text.split()))[:ERROR_DETAIL_CHARS].strip()


def first_line(text: str) -> str:
    return text.partition("\n")[0].strip()


def utf16_length(text: str) -> int:
    """How long a text is for a platform that counts UTF-16, in which most emojis are two
    characters or more."""
    return len(text.encode("utf-16-le")) // 2

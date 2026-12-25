import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from app.concurrency import each
from app.errors import as_sentence

logger = logging.getLogger(__name__)
# httpx logs every URL on INFO. Should a token ever get into one, it must not reach the log.
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE_URL = "https://graph.facebook.com"
CONNECT_TIMEOUT_S = 10.0
TIMEOUT_S = 60.0
PUBLISH_TIMEOUT_S = 120.0
RETRY_DELAYS_S = (2.0, 10.0, 30.0)
# Five minutes in all, the longest Meta recommends to ask for the status of a container.
POLL_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 60.0, 60.0, 60.0, 60.0)
CONFIRM_DELAYS_S = (5.0, 10.0, 15.0, 30.0)
CONCURRENCY = 4
ERROR_DETAIL_CHARS = 400
# Meta reports its own failures with these codes, some of them as HTTP 400.
UNCLEAR_CODES = frozenset({-1, 1, 2})
TEMPORARY_CODES = UNCLEAR_CODES | {-2}
URL = re.compile(r"https?://\S+")
REDACTED = "[redacted]"
FINISHED = "FINISHED"
IN_PROGRESS = "IN_PROGRESS"
PUBLISHED = "PUBLISHED"

Sleep = Callable[[float], Awaitable[None]]


class GraphError(Exception):
    """A request to Meta that failed, told in a full sentence without the token and without a URL.
    temporary: another attempt may work. unclear: Meta may have done what was asked all the
    same."""

    def __init__(self, message: str, *, temporary: bool = False, unclear: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.temporary = temporary
        self.unclear = unclear

    def of_slide(self, number: int) -> "GraphError":
        return GraphError(
            f"Slide {number}: {self.message}", temporary=self.temporary, unclear=self.unclear
        )


@dataclass(frozen=True)
class Page:
    id: str
    name: str
    instagram_id: str | None
    instagram_username: str | None


@dataclass(frozen=True)
class Image:
    url: str
    alt_text: str = ""


@dataclass(frozen=True)
class Content:
    """What a post shows, for both channels. What is empty is not sent, and each channel leaves out
    what it has no field for."""

    text: str
    images: tuple[Image, ...]
    ai_generated: bool = False
    collaborators: Sequence[str] = ()
    place_id: str = ""


@dataclass(frozen=True)
class Prepared:
    """A post of which everything is done that may be repeated. What is left is this one request,
    and it is the one that publishes."""

    path: str
    body: dict[str, Any]
    container_id: str | None = None


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        timeout=httpx.Timeout(TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        trust_env=False,
    )


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string(body: dict[str, Any], name: str) -> str | None:
    value = body.get(name)
    return value if isinstance(value, str) and value else None


def _given(**fields: object) -> dict[str, object]:
    return {name: value for name, value in fields.items() if value}


class Graph:
    """The Graph API with the token of one tenant, in the Authorization header of every request.
    read(), create() and edit() repeat a request that failed temporarily; what create() makes stays
    invisible until it is published, and an edit made twice is the same as made once. publish()
    sends its request once, whatever happens."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        version: str,
        token: str,
        sleep: Sleep = asyncio.sleep,
    ):
        self._client = client
        self._version = version
        self._token = token
        self.sleep = sleep

    def with_token(self, token: str) -> "Graph":
        return Graph(self._client, version=self._version, token=token, sleep=self.sleep)

    async def read(self, path: str, fields: str) -> dict[str, Any]:
        return await self._repeat("GET", path, params={"fields": fields})

    async def read_once(self, path: str, fields: str) -> dict[str, Any]:
        return await self._send("GET", path, params={"fields": fields})

    async def create(self, path: str, body: dict[str, Any]) -> str:
        """The id of what was made."""
        created = _string(await self._repeat("POST", path, json=body), "id")
        if created is None:
            raise GraphError("Meta answered without an id.")
        return created

    async def edit(self, path: str, body: dict[str, Any]) -> None:
        if (await self._repeat("POST", path, json=body)).get("success") is False:
            raise GraphError("Meta did not make the change.")

    async def publish(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._send("POST", path, json=body, timeout_s=PUBLISH_TIMEOUT_S)

    async def delete(self, path: str) -> None:
        await self._repeat("DELETE", path)

    def scrub(self, text: str) -> str:
        """The text of Meta on one line. It quotes a malformed token in full, and the URL of a
        medium it could not fetch."""
        text = " ".join(text.replace(self._token, REDACTED).split())
        return URL.sub(REDACTED, text)[:ERROR_DETAIL_CHARS].strip()

    async def _repeat(self, method: str, path: str, **content: Any) -> dict[str, Any]:
        for delay in RETRY_DELAYS_S:
            try:
                return await self._send(method, path, **content)
            except GraphError as error:
                if not error.temporary:
                    raise
                logger.info("Asking Meta again in %g seconds: %s", delay, error.message)
                await self.sleep(delay)
        return await self._send(method, path, **content)

    async def _send(
        self, method: str, path: str, *, timeout_s: float = TIMEOUT_S, **content: Any
    ) -> dict[str, Any]:
        try:
            response = await self._client.request(
                method,
                f"/{self._version}/{path}",
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=httpx.Timeout(timeout_s, connect=CONNECT_TIMEOUT_S),
                **content,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise GraphError("Meta could not be reached.", temporary=True) from None
        except httpx.TimeoutException:
            raise GraphError("Meta did not answer in time.", temporary=True, unclear=True) from None
        except httpx.RequestError:
            raise GraphError(
                "The connection to Meta broke off.", temporary=True, unclear=True
            ) from None
        try:
            body = _object(response.json())
        except ValueError:
            body = {}
        if response.is_success and body and "error" not in body:
            return body
        raise self._failure(response.status_code, _object(body.get("error")))

    def _failure(self, status: int, error: dict[str, Any]) -> GraphError:
        code, subcode = error.get("code"), error.get("error_subcode")
        unclear = status >= 500 or code in UNCLEAR_CODES or (status < 400 and not error)
        temporary = unclear or code in TEMPORARY_CODES or error.get("is_transient") is True
        numbers = [f"HTTP {status}"]
        numbers += [f"code {code}"] if code is not None else []
        numbers += [f"subcode {subcode}"] if subcode is not None else []
        verb = "failed" if unclear else "rejected the request"
        message = f"Meta {verb} ({', '.join(numbers)})"
        detail = self.scrub(_string(error, "error_user_msg") or _string(error, "message") or "")
        message = f"{message}: {as_sentence(detail)}" if detail else f"{message}."
        return GraphError(message, temporary=temporary, unclear=unclear)


async def read_page(graph: Graph, page_id: str) -> Page:
    body = await graph.read(page_id, "name,instagram_business_account{id,username}")
    instagram = _object(body.get("instagram_business_account"))
    return Page(
        id=page_id,
        name=_string(body, "name") or page_id,
        instagram_id=_string(instagram, "id"),
        instagram_username=_string(instagram, "username"),
    )


async def as_page(graph: Graph, page_id: str) -> Graph:
    """The Graph API with the token of the page itself. Facebook takes the photos of a carousel
    with no other token."""
    token = _string(await graph.read(page_id, "access_token"), "access_token")
    if token is None:
        raise GraphError(
            "Meta gave no token of the page. The system user needs the right to create content "
            "on it."
        )
    return graph.with_token(token)


async def _each_slide(
    images: Sequence[Image], make: Callable[[Image], Awaitable[str]]
) -> list[str]:
    async def one(number: int, image: Image) -> str:
        try:
            return await make(image)
        except GraphError as error:
            raise error.of_slide(number) from None

    return await each(images, one, CONCURRENCY)


class Instagram:
    """Publishes to one Instagram account. prepare() may run again after a failure, publish() and
    comment() must not run twice for one post."""

    def __init__(self, graph: Graph, account_id: str):
        self._graph = graph
        self._account_id = account_id

    async def prepare(self, content: Content) -> Prepared:
        # A slide takes none of these, so a carousel has them on its own container.
        details = _given(
            caption=content.text,
            is_ai_generated=content.ai_generated,
            collaborators=list(content.collaborators),
            location_id=content.place_id,
        )
        if len(content.images) == 1:
            container_id = await self._container(self._image(content.images[0]) | details)
        else:
            children = await _each_slide(content.images, self._slide)
            container_id = await self._container(
                {"media_type": "CAROUSEL", "children": ",".join(children)} | details
            )
        return Prepared(
            f"{self._account_id}/media_publish", {"creation_id": container_id}, container_id
        )

    async def publish(self, prepared: Prepared) -> str | None:
        """The id of the published post, or None when Meta reported a failure although its
        container says that it was published."""
        try:
            body = await self._graph.publish(prepared.path, prepared.body)
        except GraphError as error:
            delays = CONFIRM_DELAYS_S if error.unclear else ()
            if await self.was_published(prepared.body["creation_id"], delays):
                return None
            raise
        return _string(body, "id")

    async def was_published(self, container_id: str, delays: Sequence[float]) -> bool:
        """Whether a container says that its post is out, asked at once and after every delay."""
        for delay in (0.0, *delays):
            await self._graph.sleep(delay)
            try:
                body = await self._graph.read_once(container_id, "status_code")
            except GraphError as error:
                logger.info("The status of a container stays unknown: %s", error.message)
                continue
            if body.get("status_code") == PUBLISHED:
                return True
        return False

    async def permalink(self, published_id: str) -> str | None:
        return await _permalink(self._graph, published_id, "permalink")

    async def comment(self, published_id: str, text: str) -> None:
        await _comment(self._graph, published_id, text)

    @staticmethod
    def _image(image: Image) -> dict[str, object]:
        return {"image_url": image.url} | _given(alt_text=image.alt_text)

    async def _slide(self, image: Image) -> str:
        return await self._container(self._image(image) | {"is_carousel_item": True})

    async def _container(self, body: dict[str, Any]) -> str:
        """A container that is ready, to be published or to go into a carousel."""
        container_id = await self._graph.create(f"{self._account_id}/media", body)
        for delay in (*POLL_DELAYS_S, None):
            answer = await self._graph.read(container_id, "status_code,status")
            status = _string(answer, "status_code") or "missing"
            if status == FINISHED:
                return container_id
            if status != IN_PROGRESS:
                detail = self._graph.scrub(_string(answer, "status") or "")
                message = f"Instagram could not process the media (status {status})"
                raise GraphError(as_sentence(f"{message}: {detail}" if detail else message))
            if delay is not None:
                await self._graph.sleep(delay)
        raise GraphError(
            f"Instagram was still processing the media after {sum(POLL_DELAYS_S) / 60:g} minutes."
        )


class Facebook:
    """Publishes to one Facebook page, with the token of that page, see as_page(). A single photo
    is uploaded and published by the same request, so only a carousel has something to prepare."""

    def __init__(self, graph: Graph, page_id: str):
        self._graph = graph
        self._page_id = page_id

    async def prepare(self, content: Content) -> Prepared:
        place = _given(place=content.place_id)
        if len(content.images) == 1:
            photo = self._image(content.images[0]) | {"caption": content.text, "published": True}
            return Prepared(f"{self._page_id}/photos", photo | place)
        photos = await _each_slide(content.images, self._photo)
        attached = {"attached_media": [{"media_fbid": photo} for photo in photos]}
        return Prepared(f"{self._page_id}/feed", {"message": content.text} | attached | place)

    async def publish(self, prepared: Prepared) -> str | None:
        """The id of the published post."""
        body = await self._graph.publish(prepared.path, prepared.body)
        return _string(body, "post_id") or _string(body, "id")

    async def permalink(self, published_id: str) -> str | None:
        return await _permalink(self._graph, published_id, "permalink_url")

    async def label(self, published_id: str) -> None:
        """Marks a published post as made with AI. Facebook has no field for that in a new post."""
        await self._graph.edit(published_id, {"is_ai_generated": True})

    async def comment(self, published_id: str, text: str) -> None:
        await _comment(self._graph, published_id, text)

    @staticmethod
    def _image(image: Image) -> dict[str, object]:
        return {"url": image.url} | _given(alt_text_custom=image.alt_text)

    async def _photo(self, image: Image) -> str:
        return await self._graph.create(
            f"{self._page_id}/photos", self._image(image) | {"published": False}
        )


async def _comment(graph: Graph, published_id: str, text: str) -> None:
    await graph.publish(f"{published_id}/comments", {"message": text})


async def _permalink(graph: Graph, published_id: str, field: str) -> str | None:
    """The address of a published post, or None: the post is out, so a failure here is none."""
    try:
        return _string(await graph.read(published_id, field), field)
    except GraphError as error:
        logger.info("The permalink of a published post stays unknown: %s", error.message)
        return None

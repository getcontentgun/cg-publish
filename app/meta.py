import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx

from app import files
from app.answers import count, mapping, mappings, string
from app.channel import (
    CONNECT_TIMEOUT_S,
    ChannelError,
    Content,
    Image,
    Numbers,
    Prepared,
    Result,
    Sleep,
    Video,
    repeat,
    scrub,
    send,
)
from app.concurrency import each
from app.errors import as_sentence

logger = logging.getLogger(__name__)

BASE_URL = "https://graph.facebook.com"
UPLOAD_URL = "https://rupload.facebook.com/video-upload"
WEB_URL = "https://www.facebook.com"
TIMEOUT_S = 60.0
PUBLISH_TIMEOUT_S = 120.0
# Meta fetches the whole video before it answers.
UPLOAD_TIMEOUT_S = 300.0
RETRY_DELAYS_S = (2.0, 10.0, 30.0)
# Five minutes in all, the longest Meta recommends to ask for the status of a container.
POLL_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 60.0, 60.0, 60.0, 60.0)
# Half an hour in all: a long video takes Meta longer than those five minutes.
VIDEO_POLL_DELAYS_S = (5.0, 10.0, 15.0, 30.0, *(60.0,) * 29)
CONFIRM_DELAYS_S = (5.0, 10.0, 15.0, 30.0)
CONCURRENCY = 4
# Meta reports its own failures with these codes, some of them as HTTP 400.
UNCLEAR_CODES = frozenset({-1, 1, 2})
TEMPORARY_CODES = UNCLEAR_CODES | {-2}
FINISHED = "FINISHED"
IN_PROGRESS = "IN_PROGRESS"
PUBLISHED = "PUBLISHED"
UPLOADING, PROCESSING, PUBLISHING = "uploading", "processing", "publishing"
PHASES = (UPLOADING, PROCESSING, PUBLISHING)
# Meta's docs say completed, its sample code complete.
DONE = frozenset({"complete", "completed"})
BROKEN = frozenset({"error", "expired", "upload_failed"})
# With these a video can be through the last phase as well.
NOT_OUT = frozenset({"draft", "scheduled", "error"})

INSTAGRAM_METRICS = {
    "views": "views",
    "reach": "reach",
    "likes": "likes",
    "comments": "comments",
    "shares": "shares",
    "saves": "saved",
}
FACEBOOK_METRICS = {"views": "post_media_view", "reach": "post_total_media_view_unique"}
FACEBOOK_COUNTS = (
    "reactions.limit(0).summary(true),comments.filter(stream).limit(0).summary(true),shares"
)


class GraphError(ChannelError):
    """A request to Meta that failed."""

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


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        base_url=BASE_URL,
        timeout=httpx.Timeout(TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
        trust_env=False,
    )


def _given(**fields: object) -> dict[str, object]:
    return {name: value for name, value in fields.items() if value}


def _state(phase: dict[str, Any]) -> str:
    """How far a video is in one phase. The last one also says what Facebook made of it."""
    return " ".join(str(phase[name]) for name in ("status", "publish_status") if name in phase)


def _error(body: dict[str, Any]) -> dict[str, Any]:
    """What Meta says about a failure. The host that takes the videos words it in its own way."""
    details = mapping(body.get("debug_info"))
    if details:
        return {"message": details.get("message"), "is_transient": details.get("retriable")}
    return mapping(body.get("error"))


class Graph:
    """The Graph API with the token of one tenant, in the Authorization header of every request.
    read(), create() and edit() repeat a request that failed temporarily; what create() makes stays
    invisible until it is published, and an edit made twice is the same as made once. publish()
    sends its request once, whatever happens. fetch() alone asks somebody else than Meta, and
    without the token."""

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

    async def insights(self, post_id: str, metrics: Iterable[str]) -> dict[str, int]:
        """The totals of a post by their metrics, as far as Meta names them. It can name other
        periods next to the whole life of the post."""
        params = {"metric": ",".join(metrics)}
        body = await self._send("GET", f"{post_id}/insights", params=params)
        totals = {}
        for entry in mappings(body.get("data")):
            values = mappings(entry.get("values"))
            total = count(values[0], "value") if values else None
            if entry.get("period") == "lifetime" and total is not None:
                totals.setdefault(entry.get("name"), total)
        return totals

    async def create(self, path: str, body: dict[str, Any], id_name: str = "id") -> str:
        """The id of what was made."""
        created = string(await self._repeat("POST", path, json=body), id_name)
        if created is None:
            raise GraphError("Meta answered without an id.")
        return created

    async def upload(self, video_id: str, url: str) -> None:
        """Has Meta fetch a video from its URL, once. Only this host does, and it wants the token
        under another name."""
        headers = {"Authorization": f"OAuth {self._token}", "file_url": url}
        address = f"{UPLOAD_URL}/{self._version}/{video_id}"
        body = await self._request("POST", address, headers=headers, timeout_s=UPLOAD_TIMEOUT_S)
        if body.get("success") is False:
            raise GraphError("Meta did not take the video.")

    async def fetch(self, url: str) -> bytes:
        """A public file."""
        return await files.read(self._client, url, GraphError)

    async def edit(self, path: str, **content: Any) -> None:
        if (await self._repeat("POST", path, **content)).get("success") is False:
            raise GraphError("Meta did not make the change.")

    async def publish(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._send("POST", path, json=body, timeout_s=PUBLISH_TIMEOUT_S)

    async def delete(self, path: str) -> None:
        await self._repeat("DELETE", path)

    def scrub(self, text: str) -> str:
        return scrub(text, self._token)

    async def repeat(self, attempt: Callable[[], Awaitable[Result]]) -> Result:
        """What attempt() returns, tried again after a temporary failure."""
        return await repeat(attempt, RETRY_DELAYS_S, self.sleep)

    async def _repeat(self, method: str, path: str, **content: Any) -> dict[str, Any]:
        return await self.repeat(lambda: self._send(method, path, **content))

    async def _send(
        self, method: str, path: str, *, timeout_s: float = TIMEOUT_S, **content: Any
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._token}"}
        address = f"/{self._version}/{path}"
        return await self._request(method, address, headers=headers, timeout_s=timeout_s, **content)

    async def _request(
        self, method: str, address: str, *, timeout_s: float, **content: Any
    ) -> dict[str, Any]:
        response = await send(
            self._client,
            method,
            address,
            to="Meta",
            failure=GraphError,
            timeout_s=timeout_s,
            **content,
        )
        try:
            body = mapping(response.json())
        except ValueError:
            body = {}
        if response.is_success and body and not body.keys() & {"error", "debug_info"}:
            return body
        raise self._failure(response.status_code, _error(body))

    def _failure(self, status: int, error: dict[str, Any]) -> GraphError:
        code, subcode = error.get("code"), error.get("error_subcode")
        unclear = status >= 500 or code in UNCLEAR_CODES or (status < 400 and not error)
        temporary = unclear or code in TEMPORARY_CODES or error.get("is_transient") is True
        numbers = [f"HTTP {status}"]
        numbers += [f"code {code}"] if code is not None else []
        numbers += [f"subcode {subcode}"] if subcode is not None else []
        verb = "failed" if unclear else "rejected the request"
        message = f"Meta {verb} ({', '.join(numbers)})"
        detail = self.scrub(string(error, "error_user_msg") or string(error, "message") or "")
        message = f"{message}: {as_sentence(detail)}" if detail else f"{message}."
        return GraphError(message, temporary=temporary, unclear=unclear)


async def read_page(graph: Graph, page_id: str) -> Page:
    body = await graph.read(page_id, "name,instagram_business_account{id,username}")
    instagram = mapping(body.get("instagram_business_account"))
    return Page(
        id=page_id,
        name=string(body, "name") or page_id,
        instagram_id=string(instagram, "id"),
        instagram_username=string(instagram, "username"),
    )


async def as_page(graph: Graph, page_id: str) -> Graph:
    """The Graph API with the token of the page itself. Facebook takes the photos of a carousel
    with no other token."""
    token = string(await graph.read(page_id, "access_token"), "access_token")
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
        if content.video is not None:
            container_id = await self._container(self._reel(content.video) | details)
        elif len(content.images) == 1:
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
        return string(body, "id")

    async def outcome(self, container_id: str) -> None:
        """Nothing if the post of a container is out, whose id Meta does not tell any more, and a
        GraphError if Instagram does not say so."""
        if not await self.was_published(container_id, CONFIRM_DELAYS_S):
            raise GraphError(
                "The answer of Instagram was lost, and its container does not say that the post is "
                "out.",
                unclear=True,
            )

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

    async def numbers(self, published_id: str) -> Numbers:
        totals = await self._graph.insights(published_id, INSTAGRAM_METRICS.values())
        return Numbers(**{name: totals.get(metric) for name, metric in INSTAGRAM_METRICS.items()})

    @staticmethod
    def _image(image: Image) -> dict[str, object]:
        return {"image_url": image.url} | _given(alt_text=image.alt_text)

    @staticmethod
    def _reel(video: Video) -> dict[str, object]:
        reel = {"media_type": "REELS", "video_url": video.url, "share_to_feed": True}
        return reel | _given(cover_url=video.cover_url)

    async def _slide(self, image: Image) -> str:
        return await self._container(self._image(image) | {"is_carousel_item": True})

    async def _container(self, body: dict[str, Any]) -> str:
        """A container that is ready, to be published or to go into a carousel."""
        container_id = await self._graph.create(f"{self._account_id}/media", body)
        delays = VIDEO_POLL_DELAYS_S if "video_url" in body else POLL_DELAYS_S
        for delay in (*delays, None):
            answer = await self._graph.read(container_id, "status_code,status")
            status = string(answer, "status_code") or "missing"
            if status == FINISHED:
                return container_id
            if status != IN_PROGRESS:
                detail = self._graph.scrub(string(answer, "status") or "")
                message = f"Instagram could not process the media (status {status})"
                raise GraphError(as_sentence(f"{message}: {detail}" if detail else message))
            if delay is not None:
                await self._graph.sleep(delay)
        raise GraphError(
            f"Instagram was still processing the media after {sum(delays) / 60:g} minutes."
        )


class Facebook:
    """Publishes to one Facebook page, with the token of that page, see as_page(). A single photo
    is uploaded and published by the same request, so it has nothing to prepare. A video becomes a
    reel, which Facebook goes on processing after the request that publishes it."""

    def __init__(self, graph: Graph, page_id: str):
        self._graph = graph
        self._page_id = page_id

    async def prepare(self, content: Content) -> Prepared:
        place = _given(place=content.place_id)
        if content.video is not None:
            url = content.video.url
            # Each attempt makes a new video: one whose upload broke off may not take another.
            video_id = await self._graph.repeat(lambda: self._video(url))
            reel = {"video_id": video_id, "upload_phase": "finish", "video_state": "PUBLISHED"}
            details = _given(description=content.text, is_ai_generated=content.ai_generated)
            return Prepared(
                f"{self._page_id}/video_reels", reel | details | place, video_id, settles_later=True
            )
        if len(content.images) == 1:
            photo = self._image(content.images[0]) | {"caption": content.text, "published": True}
            return Prepared(f"{self._page_id}/photos", photo | place)
        photos = await _each_slide(content.images, self._photo)
        attached = {"attached_media": [{"media_fbid": photo} for photo in photos]}
        return Prepared(f"{self._page_id}/feed", {"message": content.text} | attached | place)

    async def publish(self, prepared: Prepared) -> str | None:
        """The id of the published post. A reel has none yet, and a lost answer does not matter for
        it, because outcome() asks for the video itself."""
        try:
            body = await self._graph.publish(prepared.path, prepared.body)
        except GraphError as error:
            if prepared.settles_later and error.unclear:
                logger.info("The answer about a reel was lost: %s", error.message)
                return None
            raise
        if body.get("success") is False:
            raise GraphError("Facebook did not take the post.")
        return string(body, "post_id") or string(body, "id")

    async def outcome(self, video_id: str) -> str:
        """The id of the post of a reel, as soon as it is out. A GraphError says why it is not, or
        that Facebook leaves it open."""
        if not await self.gets_through(video_id, PUBLISHING):
            minutes = sum(VIDEO_POLL_DELAYS_S) / 60
            raise GraphError(
                f"Facebook was still processing the video after {minutes:g} minutes.", unclear=True
            )
        return await self._post_of(video_id)

    async def permalink(self, published_id: str) -> str | None:
        address = await _permalink(self._graph, published_id, "permalink_url")
        return None if address is None else urljoin(WEB_URL, address)

    async def label(self, published_id: str) -> None:
        """Marks a published post as made with AI. Facebook has no field for that in a new post of
        images."""
        await self._graph.edit(published_id, json={"is_ai_generated": True})

    async def cover(self, video_id: str, url: str) -> None:
        """Gives a reel that is out its cover, which Facebook takes as a file only."""
        picture = await self._graph.repeat(lambda: self._graph.fetch(url))
        await self._graph.edit(
            f"{video_id}/thumbnails",
            data={"is_preferred": "true"},
            files={"source": ("cover.png", picture, "image/png")},
        )

    async def comment(self, published_id: str, text: str) -> None:
        await _comment(self._graph, published_id, text)

    async def gets_through(self, video_id: str, phase: str) -> bool:
        """Whether a video gets through a phase, asked at once and after every delay. A GraphError
        when Facebook cannot use the video."""
        seen = None
        for delay in (0.0, *VIDEO_POLL_DELAYS_S):
            await self._graph.sleep(delay)
            try:
                body = await self._graph.read_once(video_id, "status")
            except GraphError as error:
                logger.info("The status of a video stays unknown: %s", error.message)
                continue
            status = mapping(body.get("status"))
            phases = {name: mapping(status.get(f"{name}_phase")) for name in PHASES}
            states = ", ".join(f"{name} {_state(phases[name])}" for name in PHASES)
            if states != seen:
                logger.info("State of a video at Facebook: %s", states)
                seen = states
            wanted = phases[phase]
            if wanted.get("status") in DONE and wanted.get("publish_status") not in NOT_OUT:
                return True
            self._check(status.get("video_status"), phases.values())
        return False

    async def numbers(self, published_id: str) -> Numbers:
        """The numbers of a post, with every reaction as a like."""
        post_id = published_id if "_" in published_id else await self._post_of(published_id)
        totals = await self._graph.insights(post_id, FACEBOOK_METRICS.values())
        post = await self._graph.read_once(post_id, FACEBOOK_COUNTS)
        reactions, comments = (
            count(mapping(mapping(post.get(name)).get("summary")), "total_count")
            for name in ("reactions", "comments")
        )
        return Numbers(
            **{name: totals.get(metric) for name, metric in FACEBOOK_METRICS.items()},
            likes=reactions,
            comments=comments,
            shares=count(mapping(post.get("shares")), "count"),
        )

    @staticmethod
    def _image(image: Image) -> dict[str, object]:
        return {"url": image.url} | _given(alt_text_custom=image.alt_text)

    async def _photo(self, image: Image) -> str:
        return await self._graph.create(
            f"{self._page_id}/photos", self._image(image) | {"published": False}
        )

    async def _video(self, url: str) -> str:
        """The id of a video that Facebook has fetched, and shows to nobody yet."""
        video_id = await self._graph.create(
            f"{self._page_id}/video_reels", {"upload_phase": "start"}, "video_id"
        )
        await self._graph.upload(video_id, url)
        if not await self.gets_through(video_id, UPLOADING):
            minutes = sum(VIDEO_POLL_DELAYS_S) / 60
            raise GraphError(f"Facebook was still fetching the video after {minutes:g} minutes.")
        return video_id

    async def _post_of(self, video_id: str) -> str:
        """The id of the post of a reel, or that of its video while Meta names no other. A video can
        be commented on like a post, but has no insights."""
        try:
            post_id = string(await self._graph.read(video_id, "post_id"), "post_id")
        except GraphError as error:
            logger.info("The id of the post of a reel stays unknown: %s", error.message)
            post_id = None
        if post_id is None:
            return video_id
        return post_id if "_" in post_id else f"{self._page_id}_{post_id}"

    def _check(self, video_status: object, phases: Iterable[dict[str, Any]]) -> None:
        phases = list(phases)
        said = [
            string(entry, "message")
            for phase in phases
            for entry in (mapping(phase.get("error")), *mappings(phase.get("errors")))
        ]
        broken = video_status in BROKEN or any("error" in _state(phase) for phase in phases)
        if not broken and not any(said):
            return
        detail = self._graph.scrub(next(filter(None, said), ""))
        message = "Facebook could not process the video"
        raise GraphError(
            as_sentence(f"{message}: {detail}" if detail else message),
            temporary=video_status == "upload_failed",
        )


async def _comment(graph: Graph, published_id: str, text: str) -> None:
    await graph.publish(f"{published_id}/comments", {"message": text})


async def _permalink(graph: Graph, published_id: str, field: str) -> str | None:
    """The address of a published post, or None: the post is out, so a failure here is none."""
    try:
        return string(await graph.read(published_id, field), field)
    except GraphError as error:
        logger.info("The permalink of a published post stays unknown: %s", error.message)
        return None

import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Coroutine
from typing import Any, TypeVar

from app import meta
from app.accounts import Accounts, NotPossible
from app.config import Settings
from app.crypto import SealError
from app.notify import Notifier
from app.store import (
    COMMENT,
    COVER,
    FAILED,
    LABEL,
    PUBLISHED,
    PUBLISHING,
    UNKNOWN,
    Claim,
    Post,
    Store,
)
from app.times import DAY_S, Clock

logger = logging.getLogger(__name__)

INTERVAL_S = 30.0
# Targets at a time. One with images sends up to meta.CONCURRENCY requests, one with a video a
# single one, and the client has 100 connections. Meta works on a video for minutes, so videos are
# counted apart, and no post with images has to wait for them.
CONCURRENCY = 8
VIDEO_CONCURRENCY = 16
MAIL_PAUSE_S = 10 * 60
MAYBE_OUT = "The post may be out all the same, so look at the account before you create it again."
MAYBE_THERE = "It may be there all the same, so look at the post before you add it by hand."

Result = TypeVar("Result")


class Scheduler:
    """Publishes every post when it is due. Each target runs in a task of its own, and its status
    is stored before every step that others can see. The request that publishes is sent once: what
    became of it is stored, asked for, or left as unknown, but never tried again. The same goes for
    the one that adds the first comment."""

    def __init__(
        self,
        *,
        store: Store,
        accounts: Accounts,
        notifier: Notifier,
        config: Settings,
        clock: Clock,
    ):
        self._store = store
        self._accounts = accounts
        self._notifier = notifier
        self._config = config
        self._clock = clock
        self._slots = asyncio.Semaphore(CONCURRENCY)
        self._video_slots = asyncio.Semaphore(VIDEO_CONCURRENCY)
        self._sending: set[asyncio.Task] = set()
        self._mail_pauses: dict[tuple[str, str], tuple[int, int]] = {}
        self._telling = False
        self._stopping = False
        self._loop: asyncio.Task | None = None
        self.tasks: set[asyncio.Task] = set()

    def start(self) -> None:
        """Settles what an earlier run has left behind, and looks for due posts from now on."""
        released = self._store.release()
        if released:
            logger.info("%d targets were taken, but not sent, and are scheduled again.", released)
        for claim in self._store.in_doubt():
            self._spawn(self._settle(claim))
        for claim in self._store.incomplete():
            self._spawn(self._catch_up(claim))
        self._loop = asyncio.create_task(self._look_regularly())

    async def stop(self) -> None:
        """Takes nothing new and drops what is not sent yet, which the next start takes again. A
        request that others can see runs to its end, and its outcome is stored."""
        self._stopping = True
        given_up = {*self.tasks} if self._loop is None else {*self.tasks, self._loop}
        for task in given_up:
            task.cancel()
        if waiting := given_up | self._sending:
            await asyncio.wait(waiting)

    def tick(self) -> None:
        """Takes everything that is due and starts to publish it."""
        for claim in self._store.claim_due(self._now()):
            self._spawn(self._publish(claim))
        self._tell()

    def _now(self) -> int:
        return int(self._clock())

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        # In a context of its own: a request that publishes at once must not lend its id to the
        # log lines of other posts.
        task = asyncio.create_task(work, context=contextvars.Context())
        self.tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("A task of the scheduler failed", exc_info=error)

    async def _look_regularly(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                logger.exception("The scheduler failed and looks again in %g seconds", INTERVAL_S)
            await asyncio.sleep(INTERVAL_S)

    async def _to_the_end(self, work: Coroutine[Any, Any, Result]) -> Result:
        """Does what a stop has to wait for."""
        task = asyncio.create_task(work)
        self._sending.add(task)
        task.add_done_callback(self._sending.discard)
        return await asyncio.shield(task)

    async def _publish(self, claim: Claim) -> None:
        async with self._slots if claim.post.video is None else self._video_slots:
            try:
                self._check_late(claim)
                channel = await self._accounts.open(claim.post.tenant, claim.channel)
                prepared = await channel.prepare(_content(claim.post))
            except (NotPossible, SealError, meta.GraphError) as error:
                self._give_up(claim, FAILED, str(error))
                return
            except Exception:
                logger.exception("Preparing failed for tenant=%s", claim.post.tenant)
                self._give_up(claim, FAILED, "The service failed before it published anything.")
                return

            now = self._now()
            self._store.update_target(
                claim, now, container_id=prepared.container_id, committed_at=now
            )
            sent = await self._to_the_end(self._send(claim, channel, prepared))
            if sent is not None and prepared.settles_later:
                # Not to the end: the next start can ask for it as well.
                sent = await self._settled(claim, channel.outcome(prepared.container_id))
            if sent is not None:
                await self._complete(sent, channel)

    def _check_late(self, claim: Claim) -> None:
        tolerance = self._config.late_tolerance_minutes
        if self._now() - claim.post.publish_at > tolerance * 60:
            raise NotPossible(
                f"The service could not publish the post within {tolerance} minutes after it was "
                "due."
            )

    async def _send(
        self, claim: Claim, channel: meta.Instagram | meta.Facebook, prepared: meta.Prepared
    ) -> Claim | None:
        """Sends the request that publishes and stores what became of it, unless that has to be
        asked for later."""
        return await self._settled(
            claim, channel.publish(prepared), known=not prepared.settles_later
        )

    async def _settled(
        self, claim: Claim, answer: Awaitable[str | None], *, known: bool = True
    ) -> Claim | None:
        """Stores what became of a target that was sent, by an answer that is the id of its post or
        a failure. The target as it is then, or None if its post is not out."""
        try:
            published_id = await answer
        except meta.GraphError as error:
            if error.unclear:
                self._give_up(claim, UNKNOWN, f"{error.message} {MAYBE_OUT}")
            else:
                self._give_up(claim, FAILED, error.message)
            return None
        except Exception:
            logger.exception("Publishing failed for tenant=%s", claim.post.tenant)
            self._give_up(claim, UNKNOWN, f"The service failed while it published. {MAYBE_OUT}")
            return None
        return self._is_out(claim, published_id) if known else claim

    async def _settle(self, claim: Claim) -> None:
        """Finds out about a target that was sent right before the service stopped. Images on
        Facebook have nothing to ask for."""
        container_id, channel = claim.target.container_id, None
        if container_id is not None:
            try:
                channel = await self._accounts.open(claim.post.tenant, claim.channel)
            except (NotPossible, SealError, meta.GraphError) as error:
                logger.info("Cannot ask for a post of tenant=%s: %s", claim.post.tenant, error)
        if channel is None:
            self._give_up(claim, UNKNOWN, f"The service stopped while it published. {MAYBE_OUT}")
            return
        published = await self._settled(claim, channel.outcome(container_id))
        if published is not None:
            await self._complete(published, channel)

    async def _catch_up(self, claim: Claim) -> None:
        """Gives a post that is out the parts that a stop has kept from it, but no comment that was
        sent already."""
        if claim.target.comment_committed_at is not None:
            message = f"The service stopped while it added the comment. {MAYBE_THERE}"
            self._misses(claim, COMMENT, UNKNOWN, message)
            return
        try:
            channel = await self._accounts.open(claim.post.tenant, claim.channel)
        except (NotPossible, SealError, meta.GraphError) as error:
            for part in claim.target.owed:
                self._misses(claim, part, FAILED, str(error))
            return
        await self._complete(claim, channel)

    async def _complete(self, claim: Claim, channel: meta.Instagram | meta.Facebook) -> None:
        """Does what needs the id of a post that is out: reads its address, then adds its parts."""
        target = claim.target
        if target.published_id is None:
            for part in target.owed:
                message = "Meta did not tell the id of the post, so nothing can be added to it."
                self._misses(claim, part, FAILED, message)
            return
        permalink = target.permalink or await channel.permalink(target.published_id)
        if permalink is not None:
            self._store.update_target(claim, self._now(), permalink=permalink)
        if LABEL in target.owed:
            await self._add(claim, LABEL, channel.label(target.published_id))
        if COVER in target.owed:
            cover = channel.cover(target.container_id, claim.post.cover.url)
            await self._add(claim, COVER, cover)
        if COMMENT in target.owed:
            now = self._now()
            self._store.update_target(claim, now, comment_committed_at=now)
            comment = channel.comment(target.published_id, claim.post.first_comment)
            await self._to_the_end(self._add(claim, COMMENT, comment))

    async def _add(self, claim: Claim, part: str, request: Awaitable[None]) -> None:
        try:
            await request
        except meta.GraphError as error:
            if error.unclear:
                self._misses(claim, part, UNKNOWN, f"{error.message} {MAYBE_THERE}")
            else:
                self._misses(claim, part, FAILED, error.message)
        except Exception:
            logger.exception("Adding the %s failed for tenant=%s", part, claim.post.tenant)
            message = f"The service failed while it added the {part}. {MAYBE_THERE}"
            self._misses(claim, part, UNKNOWN, message)
        else:
            self._store.update_target(claim, self._now(), **{f"{part}_status": PUBLISHED})

    def _is_out(self, claim: Claim, published_id: str | None) -> Claim:
        now = self._now()
        # In one step with the status, or a stop right after it would lose them.
        owed = {f"{part}_status": PUBLISHING for part in claim.parts}
        self._store.update_target(
            claim, now, status=PUBLISHED, published_id=published_id, published_at=now, **owed
        )
        logger.info(
            "Published tenant=%s channel=%s post=%s",
            claim.post.tenant,
            claim.channel,
            claim.post.id,
        )
        return self._store.reread(claim)

    def _misses(self, claim: Claim, part: str, status: str, message: str) -> None:
        columns = {f"{part}_status": status, f"{part}_error": message}
        self._store.update_target(claim, self._now(), **columns)
        logger.warning(
            "Not added tenant=%s channel=%s post=%s part=%s status=%s: %s",
            claim.post.tenant,
            claim.channel,
            claim.post.id,
            part,
            status,
            message,
        )
        self._tell()

    def _give_up(self, claim: Claim, status: str, message: str) -> None:
        self._store.update_target(claim, self._now(), status=status, error=message)
        logger.warning(
            "Not published tenant=%s channel=%s post=%s status=%s: %s",
            claim.post.tenant,
            claim.channel,
            claim.post.id,
            status,
            message,
        )
        self._tell()

    def _tell(self) -> None:
        if not self._telling and not self._stopping:
            self._telling = True
            self._spawn(self._tell_all())

    async def _tell_all(self) -> None:
        """Sends the mails that are still to be sent. One that does not go out is tried again after
        a pause that doubles every time, up to a day."""
        try:
            while waiting := [claim for claim in self._store.untold() if self._may_tell(claim)]:
                for claim in waiting:
                    await self._tell_one(claim)
        finally:
            self._telling = False

    def _may_tell(self, claim: Claim) -> bool:
        _, until = self._mail_pauses.get((claim.post.id, claim.channel), (0, 0))
        return until <= self._now()

    async def _tell_one(self, claim: Claim) -> None:
        key = (claim.post.id, claim.channel)
        connection = self._store.connection(claim.post.tenant)
        try:
            if connection is not None:
                await self._notifier.tell(claim, connection)
        except Exception as error:
            pause = min(2 * self._mail_pauses.get(key, (MAIL_PAUSE_S // 2, 0))[0], DAY_S)
            self._mail_pauses[key] = (pause, self._now() + pause)
            # The type alone: what smtplib says can hold the address.
            logger.warning(
                "No mail went out about tenant=%s post=%s: %s",
                claim.post.tenant,
                claim.post.id,
                type(error).__name__,
            )
            return
        self._mail_pauses.pop(key, None)
        self._store.update_target(claim, self._now(), notified_at=self._now())


def _content(post: Post) -> meta.Content:
    if post.video is None:
        images = tuple(meta.Image(medium.url, medium.alt_text) for medium in post.media)
        shown = {"images": images}
    else:
        cover_url = "" if post.cover is None else post.cover.url
        shown = {"video": meta.Video(post.video.url, cover_url)}
    return meta.Content(
        text=post.text,
        **shown,
        ai_generated=post.ai_generated,
        collaborators=post.collaborators,
        place_id=post.place_id,
    )

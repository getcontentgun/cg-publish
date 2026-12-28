import asyncio
import contextvars
import logging
from collections.abc import Awaitable, Callable, Coroutine
from functools import partial
from typing import Any, TypeVar

from app import tiktok
from app.accounts import Account, Accounts, NotPossible
from app.channel import PUBLIC, ChannelError, Content, Image, Prepared, Video
from app.config import Settings
from app.consents import Consents
from app.crypto import SealError
from app.notify import Notifier
from app.store import (
    COMMENT,
    COVER,
    FAILED,
    LABEL,
    LINKEDIN,
    PUBLISHED,
    PUBLISHING,
    TIKTOK,
    UNKNOWN,
    Claim,
    Grant,
    Post,
    Store,
    platform,
)
from app.times import DAY_S, Clock

logger = logging.getLogger(__name__)

INTERVAL_S = 30.0
# Targets at a time. One with images sends up to meta.CONCURRENCY requests, one with a video a
# single one, and the client has 100 connections. A video takes minutes on every channel, and on
# the slow ones every post does, so these are counted apart, and no other post has to wait for them.
CONCURRENCY = 8
VIDEO_CONCURRENCY = 16
SLOW = (TIKTOK, LINKEDIN)
MAIL_PAUSE_S = 10 * 60
# When the reminder goes out that the consent for an account ends. It can last for only a few days,
# and then the reminder does not follow at once.
REMIND_BEFORE_S = 7 * DAY_S
REMIND_AFTER_S = DAY_S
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
        consents: Consents,
        notifier: Notifier,
        config: Settings,
        clock: Clock,
    ):
        self._store = store
        self._accounts = accounts
        self._consents = consents
        self._notifier = notifier
        self._config = config
        self._clock = clock
        self._slots = asyncio.Semaphore(CONCURRENCY)
        self._video_slots = asyncio.Semaphore(VIDEO_CONCURRENCY)
        self._sending: set[asyncio.Task] = set()
        self._mail_pauses: dict[tuple[str, ...], tuple[int, int]] = {}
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
        self._spawn(self._consents.look_after())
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
        takes_minutes = claim.post.video is not None or claim.channel in SLOW
        async with self._video_slots if takes_minutes else self._slots:
            try:
                self._check_late(claim)
                channel = await self._accounts.open(claim.post.tenant, claim.channel)
                prepared = await channel.prepare(_content(claim.post))
            except (NotPossible, SealError, ChannelError) as error:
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
                sent = await self._settled(sent, channel.outcome(sent.target.container_id))
            if sent is not None:
                await self._complete(sent, channel)

    def _check_late(self, claim: Claim) -> None:
        tolerance = self._config.late_tolerance_minutes
        if self._now() - claim.post.publish_at > tolerance * 60:
            raise NotPossible(
                f"The service could not publish the post within {tolerance} minutes after it was "
                "due."
            )

    async def _send(self, claim: Claim, channel: Account, prepared: Prepared) -> Claim | None:
        """Sends the request that publishes and stores what became of it, or what to ask for that
        with later."""
        if prepared.settles_later:
            return await self._settled(claim, channel.publish(prepared), self._waits)
        return await self._settled(claim, channel.publish(prepared))

    async def _settled(
        self,
        claim: Claim,
        answer: Awaitable[str | None],
        then: Callable[[Claim, str | None], Claim] | None = None,
    ) -> Claim | None:
        """Stores what became of a target that was sent, by an answer that is the id of its post or
        a failure. The target as it is then, or None if its post is not out."""
        try:
            answered = await answer
        except ChannelError as error:
            if error.unclear:
                self._give_up(claim, UNKNOWN, f"{error.message} {MAYBE_OUT}")
            else:
                self._give_up(claim, FAILED, error.message)
            return None
        except Exception:
            logger.exception("Publishing failed for tenant=%s", claim.post.tenant)
            self._give_up(claim, UNKNOWN, f"The service failed while it published. {MAYBE_OUT}")
            return None
        return (then or self._is_out)(claim, answered)

    def _waits(self, claim: Claim, container_id: str | None) -> Claim:
        """Stores the id that a platform can be asked with only from its answer on, unless there
        was one before."""
        claim = self._store.reread(claim)
        if claim.target.container_id is not None:
            return claim
        self._store.update_target(claim, self._now(), container_id=container_id)
        return self._store.reread(claim)

    async def _settle(self, claim: Claim) -> None:
        """Finds out about a target that was sent right before the service stopped. Not every post
        has something to ask for."""
        container_id, channel = claim.target.container_id, None
        if container_id is not None:
            try:
                channel = await self._accounts.open(claim.post.tenant, claim.channel)
            except (NotPossible, SealError, ChannelError) as error:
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
        except (NotPossible, SealError, ChannelError) as error:
            for part in claim.target.owed:
                self._misses(claim, part, FAILED, str(error))
            return
        await self._complete(claim, channel)

    async def _complete(self, claim: Claim, channel: Account) -> None:
        """Does what needs the id of a post that is out: reads its address, then adds its parts."""
        if claim.channel == TIKTOK and claim.target.published_id is None:
            claim = await self._with_id(claim, channel)
        target = claim.target
        if target.published_id is None:
            message = (
                f"{platform(claim.channel)} did not tell the id of the post, so nothing can be "
                "added to it."
            )
            for part in target.owed:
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

    async def _with_id(self, claim: Claim, channel: tiktok.TikTok) -> Claim:
        """The target of a post that is out on TikTok, with the id of the post if TikTok tells it
        soon. If it takes longer, the numbers ask for it once more."""
        if claim.post.tiktok.privacy != PUBLIC:
            return claim
        published_id = await channel.post_id(claim.target.container_id, tiktok.ID_DELAYS_S)
        if published_id is None:
            return claim
        self._store.update_target(claim, self._now(), published_id=published_id)
        return self._store.reread(claim)

    async def _add(self, claim: Claim, part: str, request: Awaitable[None]) -> None:
        try:
            await request
        except ChannelError as error:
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
            while waiting := self._mails():
                for about, mail in waiting:
                    await self._try_to_tell(about, mail)
        finally:
            self._telling = False

    def _mails(self) -> list[tuple[tuple[str, ...], Callable[[], Awaitable[None]]]]:
        """What sends each mail, by the tenant, the channel and the post that it is about, but for
        those that wait for another try."""
        now = self._now()
        mails = {
            (claim.post.tenant, claim.channel, claim.post.id): partial(self._tell_of, claim)
            for claim in self._store.untold()
        } | {
            (grant.tenant, grant.channel): partial(self._remind_of, grant)
            for grant in self._store.ending(now + REMIND_BEFORE_S, now - REMIND_AFTER_S)
            if self._accounts.can_be_connected(grant.tenant, grant.channel)
        }
        return [
            (about, mail)
            for about, mail in mails.items()
            if self._mail_pauses.get(about, (0, 0))[1] <= now
        ]

    async def _try_to_tell(
        self, about: tuple[str, ...], mail: Callable[[], Awaitable[None]]
    ) -> None:
        try:
            await mail()
        except Exception as error:
            pause = min(2 * self._mail_pauses.get(about, (MAIL_PAUSE_S // 2, 0))[0], DAY_S)
            self._mail_pauses[about] = (pause, self._now() + pause)
            names = zip(("tenant", "channel", "post"), about, strict=False)
            # The type alone: what smtplib says can hold the address.
            logger.warning(
                "No mail went out about %s: %s",
                " ".join(f"{name}={value}" for name, value in names),
                type(error).__name__,
            )
        else:
            self._mail_pauses.pop(about, None)

    async def _tell_of(self, claim: Claim) -> None:
        connection = self._store.contact(claim.post.tenant, claim.channel)
        if connection is not None:
            await self._notifier.tell(claim, connection)
        self._store.update_target(claim, self._now(), notified_at=self._now())

    async def _remind_of(self, grant: Grant) -> None:
        """Tells who connected an account that its owner has to agree again, with a link for it."""
        link = self._store.new_link(grant.tenant, grant.channel, grant.notify, self._now())
        await self._notifier.remind(grant, link)
        self._store.update_grant(grant, reminded_at=self._now())


def _content(post: Post) -> Content:
    if post.video is not None:
        cover_url = "" if post.cover is None else post.cover.url
        shown = {"video": Video(post.video.url, cover_url, post.video.seconds)}
    elif post.document is not None:
        shown = {"document_url": post.document.url}
    else:
        images = (Image(medium.url, medium.alt_text, medium.jpeg_url) for medium in post.media)
        shown = {"images": tuple(images)}
    return Content(
        text=post.text,
        **shown,
        ai_generated=post.ai_generated,
        collaborators=post.collaborators,
        place_id=post.place_id,
        tiktok=post.tiktok,
        youtube=post.youtube,
    )

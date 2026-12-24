import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import replace

from app.assets import Assets
from app.config import Settings
from app.errors import ApiError
from app.store import CANCELLED, INSTAGRAM, SCHEDULED, Post, Store, Target
from app.times import DAY_S, Clock, timestamp

logger = logging.getLogger(__name__)

MAX_MEDIA = 20
MAX_TEXT_CHARS = 20_000
MAX_INSTAGRAM_CHARS = 2200
KEEP_S = 7 * DAY_S
SAME_POST_S = 10 * 60
LAST_CHANGE_S = 60
# A client that sends the time of its own clock for "now" is a little late when the request arrives.
PAST_S = 60
OUTPUT = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.png")


def new_id() -> str:
    return f"po_{secrets.token_urlsafe(18)}"


class Posts:
    """What a tenant may create, change and cancel, and until when."""

    def __init__(self, store: Store, assets: Assets, config: Settings, clock: Clock):
        self._store = store
        self._assets = assets
        self._config = config
        self._clock = clock

    def get(self, tenant: str, post_id: str) -> Post:
        post = self._store.post(tenant, post_id)
        if post is None:
            raise ApiError(404, "Unknown post.")
        return post

    async def create(
        self,
        tenant: str,
        *,
        text: str,
        channels: Sequence[str],
        media: Sequence[str],
        publish_at: int | None,
    ) -> Post:
        """Stores a post. Without a time it is due at once."""
        now = int(self._clock())
        publish_at = now if publish_at is None else publish_at
        self._check_channels(tenant, channels)
        self._check_text(text, channels)
        self._check_time(publish_at, now)
        self._check_media(tenant, media)
        post = Post(
            id=new_id(),
            tenant=tenant,
            text=text,
            publish_at=publish_at,
            created_at=now,
            updated_at=now,
            media=await self._assets.keep(tenant, media, publish_at + KEEP_S),
            targets=tuple(Target(channel) for channel in dict.fromkeys(channels)),
        )
        same = self._store.add_post(post, now - SAME_POST_S)
        if same is not None:
            raise ApiError(
                409,
                f"This post exists already as {same}, created less than "
                f"{SAME_POST_S // 60} minutes ago.",
            )
        logger.info(
            "Post created tenant=%s post=%s channels=%s media=%d publish_at=%s",
            tenant,
            post.id,
            ",".join(target.channel for target in post.targets),
            len(post.media),
            timestamp(publish_at),
        )
        return self.get(tenant, post.id)

    async def change(
        self,
        tenant: str,
        post_id: str,
        *,
        text: str | None = None,
        channels: Sequence[str] | None = None,
        media: Sequence[str] | None = None,
        publish_at: int | None = None,
    ) -> Post:
        """Changes what is given and leaves the rest as it is."""
        now = int(self._clock())
        before = self.get(tenant, post_id)
        self._check_scheduled(before)
        if before.publish_at - now <= LAST_CHANGE_S:
            raise ApiError(409, "The post is due within a minute and can no longer be changed.")

        after = replace(before, updated_at=now)
        if text is not None:
            after = replace(after, text=text)
        if channels is not None:
            self._check_channels(tenant, channels)
            after = replace(
                after, targets=tuple(Target(channel) for channel in dict.fromkeys(channels))
            )
        if publish_at is not None:
            self._check_time(publish_at, now)
            after = replace(after, publish_at=publish_at)
        self._check_text(after.text, [target.channel for target in after.targets])

        # An answer names the kept copies, so they may come back in place of the outputs.
        outputs = {medium.url: medium.source_url for medium in before.media}
        sources = [medium.source_url for medium in before.media]
        if media is not None:
            self._check_media(tenant, [url for url in media if url not in outputs])
            sources = [outputs.get(url, url) for url in media]
        until = after.publish_at + KEEP_S
        if media is not None or any(medium.expires_at < until for medium in before.media):
            after = replace(after, media=await self._assets.keep(tenant, sources, until))

        if not self._store.replace_post(before, after):
            raise ApiError(409, "The post has changed in the meantime. Read it again.")
        logger.info(
            "Post changed tenant=%s post=%s publish_at=%s",
            tenant,
            post_id,
            timestamp(after.publish_at),
        )
        return self.get(tenant, post_id)

    def cancel(self, tenant: str, post_id: str) -> Post:
        post = self.get(tenant, post_id)
        self._check_scheduled(post)
        targets = tuple(replace(target, status=CANCELLED) for target in post.targets)
        self._store.replace_post(
            post, replace(post, targets=targets, updated_at=int(self._clock()))
        )
        logger.info("Post cancelled tenant=%s post=%s", tenant, post_id)
        return self.get(tenant, post_id)

    def _check_scheduled(self, post: Post) -> None:
        states = [
            f"{target.channel} is {target.status}"
            for target in post.targets
            if target.status != SCHEDULED
        ]
        if states:
            raise ApiError(
                409, f"Only a scheduled post can be changed or cancelled: {', '.join(states)}."
            )

    def _check_channels(self, tenant: str, channels: Sequence[str]) -> None:
        connection = self._store.connection(tenant)
        connected = () if connection is None else connection.channels
        for channel in channels:
            if channel not in [account.channel for account in connected]:
                raise ApiError(
                    400, f"channels: {channel.capitalize()} is not connected for this tenant."
                )

    def _check_text(self, text: str, channels: Sequence[str]) -> None:
        if INSTAGRAM in channels and len(text) > MAX_INSTAGRAM_CHARS:
            raise ApiError(
                400,
                f"text: Instagram takes at most {MAX_INSTAGRAM_CHARS} characters, "
                f"and this text has {len(text)}.",
            )

    def _check_time(self, publish_at: int, now: int) -> None:
        if publish_at < now - PAST_S:
            raise ApiError(400, "publish_at: The time has passed already.")
        if publish_at > now + self._config.max_schedule_days * DAY_S:
            raise ApiError(
                400,
                f"publish_at: The time may be at most {self._config.max_schedule_days} days ahead.",
            )

    def _check_media(self, tenant: str, urls: Sequence[str]) -> None:
        base = f"{self._config.public_files_url}/o/{tenant}/"
        for url in urls:
            if not url.startswith(base) or not OUTPUT.fullmatch(url[len(base) :]):
                raise ApiError(
                    400,
                    "media: Every entry must be the URL of a PNG that this tenant rendered with "
                    f'"output": "url", so it starts with {base}.',
                )

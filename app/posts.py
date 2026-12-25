import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from app.assets import Assets
from app.config import Settings
from app.errors import ApiError
from app.store import CANCELLED, INSTAGRAM, SCHEDULED, Medium, Post, Store, Target
from app.times import DAY_S, Clock, timestamp

logger = logging.getLogger(__name__)

MAX_MEDIA = 20
MAX_TEXT_CHARS = 20_000
MAX_COMMENT_CHARS = 8000
MAX_INSTAGRAM_CHARS = 2200
MAX_ALT_TEXT_CHARS = 1000
MAX_COLLABORATORS = 3
KEEP_S = 7 * DAY_S
SAME_POST_S = 10 * 60
LAST_CHANGE_S = 60
# A client that sends the time of its own clock for "now" is a little late when the request arrives.
PAST_S = 60
OUTPUT = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.png")


def new_id() -> str:
    return f"po_{secrets.token_urlsafe(18)}"


class Posts:
    """What a tenant may create, change and cancel, and until when. content are the fields of a post
    that need no work: text, ai_generated, collaborators, place_id and first_comment."""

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
        channels: Sequence[str],
        media: Sequence[str],
        alt_texts: Sequence[str],
        publish_at: int | None,
        **content: Any,
    ) -> Post:
        """Stores a post. Without a time it is due at once."""
        now = int(self._clock())
        publish_at = now if publish_at is None else publish_at
        post = Post(
            id=new_id(),
            tenant=tenant,
            publish_at=publish_at,
            created_at=now,
            updated_at=now,
            media=(),
            targets=_targets(channels),
            **content,
        )
        self._check_channels(tenant, channels)
        self._check_content(post)
        self._check_time(publish_at, now)
        self._check_media(tenant, media)
        self._check_alt_texts(alt_texts, media)
        kept = await self._assets.keep(tenant, media, publish_at + KEEP_S)
        post = replace(post, media=_described(kept, alt_texts))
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
        channels: Sequence[str] | None = None,
        media: Sequence[str] | None = None,
        alt_texts: Sequence[str] | None = None,
        publish_at: int | None = None,
        **content: Any,
    ) -> Post:
        """Changes what is given and leaves the rest as it is."""
        now = int(self._clock())
        before = self.get(tenant, post_id)
        self._check_scheduled(before)
        if before.publish_at - now <= LAST_CHANGE_S:
            raise ApiError(409, "The post is due within a minute and can no longer be changed.")

        after = replace(before, updated_at=now, **content)
        if channels is not None:
            self._check_channels(tenant, channels)
            after = replace(after, targets=_targets(channels))
        if publish_at is not None:
            self._check_time(publish_at, now)
            after = replace(after, publish_at=publish_at)
        self._check_content(after)

        sources = [medium.source_url for medium in before.media]
        described = [medium.alt_text for medium in before.media]
        if media is not None:
            # An answer names the kept copies, so they may come back in place of the outputs.
            outputs = {medium.url: medium.source_url for medium in before.media}
            self._check_media(tenant, [url for url in media if url not in outputs])
            known = dict(zip(sources, described, strict=True))
            sources = [outputs.get(url, url) for url in media]
            described = [known.get(source, "") for source in sources]
        if alt_texts is not None:
            self._check_alt_texts(alt_texts, sources)
            described = alt_texts
        kept, until = before.media, after.publish_at + KEEP_S
        if media is not None or any(medium.expires_at < until for medium in kept):
            kept = await self._assets.keep(tenant, sources, until)
        after = replace(after, media=_described(kept, described))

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

    def _check_content(self, post: Post) -> None:
        if INSTAGRAM not in [target.channel for target in post.targets]:
            if post.collaborators:
                raise ApiError(
                    400, "collaborators: Only Instagram has them, and the post does not go there."
                )
            return
        for field, text in (("text", post.text), ("first_comment", post.first_comment)):
            if len(text) > MAX_INSTAGRAM_CHARS:
                raise ApiError(
                    400,
                    f"{field}: Instagram takes at most {MAX_INSTAGRAM_CHARS} characters, "
                    f"and this text has {len(text)}.",
                )

    def _check_alt_texts(self, alt_texts: Sequence[str], media: Sequence[str]) -> None:
        if alt_texts and len(alt_texts) != len(media):
            raise ApiError(
                400,
                f"alt_texts: Give one per image, so {len(media)} in this post, and an empty text "
                "for an image without one.",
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


def _targets(channels: Sequence[str]) -> tuple[Target, ...]:
    return tuple(Target(channel) for channel in dict.fromkeys(channels))


def _described(media: Sequence[Medium], alt_texts: Sequence[str]) -> tuple[Medium, ...]:
    """The media with their alt texts, or without any when there are none."""
    texts = alt_texts or [""] * len(media)
    return tuple(replace(medium, alt_text=text) for medium, text in zip(media, texts, strict=True))

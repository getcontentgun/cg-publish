import logging
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from app.assets import Assets, is_video
from app.config import Settings
from app.errors import ApiError
from app.store import CANCELLED, FACEBOOK, INSTAGRAM, SCHEDULED, Medium, Post, Store, Target
from app.times import DAY_S, Clock, timestamp

logger = logging.getLogger(__name__)

MAX_MEDIA = 20
MAX_TEXT_CHARS = 20_000
MAX_COMMENT_CHARS = 8000
MAX_INSTAGRAM_CHARS = 2200
MAX_ALT_TEXT_CHARS = 1000
MAX_COLLABORATORS = 3
MAX_FACEBOOK_SECONDS = 90
MIN_FACEBOOK_SIDE = 540
FACEBOOK_RATIO = 16 / 9
# A common size such as 1366 x 768 is not exactly 16:9.
RATIO_TOLERANCE = 0.01
KEEP_S = 7 * DAY_S
SAME_POST_S = 10 * 60
LAST_CHANGE_S = 60
# A client that sends the time of its own clock for "now" is a little late when the request arrives.
PAST_S = 60
IMAGE = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.png")
VIDEO = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.mp4")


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
        cover: str,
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
        self._check_outputs(tenant, media)
        self._check_cover(tenant, cover)
        self._check_media(media, cover, alt_texts)
        kept = await self._assets.keep(tenant, _names(media, cover), publish_at + KEEP_S)
        post = replace(post, media=_media(kept, media, alt_texts), cover=kept.get(cover))
        self._check_video(post)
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
        cover: str | None = None,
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
        covered = "" if before.cover is None else before.cover.source_url
        # An answer names the kept copies, so they may come back in place of the outputs.
        if media is not None:
            outputs = {medium.url: medium.source_url for medium in before.media}
            self._check_outputs(tenant, [url for url in media if url not in outputs])
            known = dict(zip(sources, described, strict=True))
            sources = [outputs.get(url, url) for url in media]
            described = [known.get(source, "") for source in sources]
        if cover is not None and (before.cover is None or cover != before.cover.url):
            self._check_cover(tenant, cover)
            covered = cover
        if alt_texts is not None:
            described = alt_texts
        self._check_media(sources, covered, described)

        kept = {medium.source_url: medium for medium in before.files}
        until = after.publish_at + KEEP_S
        swapped = media is not None or cover is not None
        if swapped or any(medium.expires_at < until for medium in before.files):
            kept = await self._assets.keep(tenant, _names(sources, covered), until)
        after = replace(after, media=_media(kept, sources, described), cover=kept.get(covered))
        self._check_video(after)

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

    def _check_time(self, publish_at: int, now: int) -> None:
        if publish_at < now - PAST_S:
            raise ApiError(400, "publish_at: The time has passed already.")
        if publish_at > now + self._config.max_schedule_days * DAY_S:
            raise ApiError(
                400,
                f"publish_at: The time may be at most {self._config.max_schedule_days} days ahead.",
            )

    def _is_output(self, tenant: str, url: str, *kinds: re.Pattern[str]) -> bool:
        base = self._outputs(tenant)
        return url.startswith(base) and any(kind.fullmatch(url[len(base) :]) for kind in kinds)

    def _outputs(self, tenant: str) -> str:
        return f"{self._config.public_files_url}/o/{tenant}/"

    def _check_outputs(self, tenant: str, media: Sequence[str]) -> None:
        if not all(self._is_output(tenant, url, IMAGE, VIDEO) for url in media):
            raise ApiError(
                400,
                "media: Every entry must be the URL of a PNG that this tenant rendered with "
                '"output": "url", or of a video that it uploaded, so it starts with '
                f"{self._outputs(tenant)}.",
            )

    def _check_cover(self, tenant: str, cover: str) -> None:
        if cover and not self._is_output(tenant, cover, IMAGE):
            raise ApiError(
                400,
                'cover: It must be the URL of a PNG that this tenant rendered with "output": '
                f'"url", so it starts with {self._outputs(tenant)}.',
            )

    def _check_media(self, media: Sequence[str], cover: str, alt_texts: Sequence[str]) -> None:
        if any(is_video(url) for url in media):
            if len(media) > 1:
                raise ApiError(
                    400, "media: A video is a post of its own, without images or another video."
                )
            if any(alt_texts):
                raise ApiError(
                    400, "alt_texts: Only images have them, and this post shows a video."
                )
        elif cover:
            raise ApiError(
                400,
                "cover: Only a video has one, and this post shows images. An empty text removes "
                "it.",
            )
        if alt_texts and len(alt_texts) != len(media):
            raise ApiError(
                400,
                f"alt_texts: Give one per image, so {len(media)} in this post, and an empty text "
                "for an image without one.",
            )

    def _check_video(self, post: Post) -> None:
        """What Facebook does not take. The limits of Instagram are wider, and contentgun-assets
        checks them when a video is uploaded."""
        video = post.video
        if video is None or FACEBOOK not in [target.channel for target in post.targets]:
            return
        size = f"{video.width} x {video.height} pixels"
        shorter, longer = sorted((video.width, video.height))
        if video.seconds > MAX_FACEBOOK_SECONDS:
            reason = (
                f"of at most {MAX_FACEBOOK_SECONDS} seconds, and this one has {video.seconds:g}"
            )
        elif longer / shorter > FACEBOOK_RATIO * (1 + RATIO_TOLERANCE):
            reason = f"from 9:16 to 16:9 only, and this one has {size}"
        elif shorter < MIN_FACEBOOK_SIDE:
            reason = (
                f"of at least {MIN_FACEBOOK_SIDE} pixels on the shorter side, and this one "
                f"has {size}"
            )
        else:
            return
        raise ApiError(
            400, f"media: Facebook takes a video {reason}. It can go to Instagram alone."
        )


def _targets(channels: Sequence[str]) -> tuple[Target, ...]:
    return tuple(Target(channel) for channel in dict.fromkeys(channels))


def _names(media: Sequence[str], cover: str) -> dict[str, str]:
    """What an error calls each file of a post."""
    names = {}
    for number, url in enumerate(media, start=1):
        names.setdefault(url, "media: The video" if is_video(url) else f"media: Image {number}")
    return names | ({cover: "cover: The image"} if cover else {})


def _media(
    kept: Mapping[str, Medium], sources: Sequence[str], alt_texts: Sequence[str]
) -> tuple[Medium, ...]:
    """The kept media in their order, with their alt texts, or without any when there are none."""
    texts = alt_texts or [""] * len(sources)
    return tuple(
        replace(kept[source], alt_text=text) for source, text in zip(sources, texts, strict=True)
    )

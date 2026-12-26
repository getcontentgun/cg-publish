import logging
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from app.assets import Assets
from app.channel import PRIVATE, PUBLIC, utf16_length
from app.config import Settings
from app.errors import ApiError
from app.files import is_document, is_video
from app.store import (
    CANCELLED,
    FACEBOOK,
    INSTAGRAM,
    LINKEDIN,
    META,
    NAMES,
    OPTIONS,
    SCHEDULED,
    TIKTOK,
    YOUTUBE,
    Medium,
    Post,
    Store,
    Target,
)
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
MAX_TIKTOK_CHARS = 2200
MAX_TIKTOK_CHARS_WITH_IMAGES = 4000
MAX_TIKTOK_SECONDS = 600
MIN_TIKTOK_SIDE = 360
MAX_YOUTUBE_BYTES = 5000
MAX_YOUTUBE_TITLE_CHARS = 100
MAX_LINKEDIN_CHARS = 3000
MAX_LINKEDIN_COMMENT_CHARS = 1250
LINKEDIN_RATIO = 2.4
IMAGES, A_VIDEO, A_PDF = "images", "a video", "a PDF"
KEEP_S = 7 * DAY_S
SAME_POST_S = 10 * 60
LAST_CHANGE_S = 60
# A client that sends the time of its own clock for "now" is a little late when the request arrives.
PAST_S = 60
IMAGE = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.png")
VIDEO = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.mp4")
DOCUMENT = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+\.pdf")
# What not every channel takes. A post can have it as soon as it goes to one of these channels; the
# others leave it out.
ONLY_ON = {
    "collaborators": (INSTAGRAM,),
    "place_id": META,
    "ai_generated": (INSTAGRAM, FACEBOOK, TIKTOK, YOUTUBE),
    "alt_texts": (INSTAGRAM, FACEBOOK, LINKEDIN),
}


def new_id() -> str:
    return f"po_{secrets.token_urlsafe(18)}"


class Posts:
    """What a tenant may create, change and cancel, and until when. content are the fields of a
    post that need no work, such as text and place_id, and the settings for single channels, see
    OPTIONS."""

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
        content |= _options(channels, {name: content.pop(name, None) for name in OPTIONS})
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
        self._check_media(media, cover, alt_texts, channels)
        self._check_tiktok(post, media)
        kept = await self._assets.keep(
            tenant, _names(media, cover), publish_at + KEEP_S, jpeg=_needs_jpeg(channels, media)
        )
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

        given = {name: content.pop(name, None) for name in OPTIONS}
        after = replace(before, updated_at=now, **content)
        if channels is not None:
            self._check_channels(tenant, channels)
            after = replace(after, targets=_targets(channels))
        after = replace(after, **_options(_channels(after), given, before))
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
        self._check_media(sources, covered, described, _channels(after))
        self._check_tiktok(after, sources)

        kept = {medium.source_url: medium for medium in before.files}
        until = after.publish_at + KEEP_S
        jpeg = _needs_jpeg(_channels(after), sources)
        if (
            media is not None
            or cover is not None
            or any(medium.expires_at < until for medium in before.files)
            or (jpeg and not all(medium.jpeg_url for medium in before.media))
        ):
            kept = await self._assets.keep(tenant, _names(sources, covered), until, jpeg=jpeg)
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
        connected = [account.channel for account in self._store.channels(tenant)]
        for channel in channels:
            if channel not in connected:
                raise ApiError(400, f"channels: {NAMES[channel]} is not connected for this tenant.")

    def _check_content(self, post: Post) -> None:
        channels = _channels(post)
        for field in ("collaborators", "place_id", "ai_generated"):
            if getattr(post, field):
                _check_goes_there(field, channels)
        if post.first_comment and not any(post.takes_comment(channel) for channel in channels):
            raise ApiError(
                400,
                "first_comment: TikTok takes none, and YouTube none on a video that is private or "
                "made for kids. The post goes nowhere else.",
            )
        if INSTAGRAM in channels:
            _check_length("text", post.text, INSTAGRAM, MAX_INSTAGRAM_CHARS)
            _check_length("first_comment", post.first_comment, INSTAGRAM, MAX_INSTAGRAM_CHARS)
        if YOUTUBE in channels:
            self._check_youtube(post)
        if LINKEDIN in channels:
            text, comment = post.text, post.first_comment
            _check_length("text", text, LINKEDIN, MAX_LINKEDIN_CHARS, length=utf16_length(text))
            _check_length(
                "first_comment",
                comment,
                LINKEDIN,
                MAX_LINKEDIN_COMMENT_CHARS,
                length=utf16_length(comment),
            )

    def _check_youtube(self, post: Post) -> None:
        title = post.youtube.title
        if any(sign in title for sign in "<>\r\n"):
            raise ApiError(400, "youtube.title: YouTube takes one line without < and >.")
        if any(sign in post.text for sign in "<>"):
            raise ApiError(400, "text: YouTube takes no text with < or >.")
        length = utf16_length(title or post.title)
        if length > MAX_YOUTUBE_TITLE_CHARS:
            named = "this one" if title else "the first line of the text, which stands in for it,"
            raise ApiError(
                400,
                f"youtube.title: YouTube takes at most {MAX_YOUTUBE_TITLE_CHARS} characters, and "
                f"{named} has {length}.",
            )
        size = len(post.text.encode())
        _check_length("text", post.text, YOUTUBE, MAX_YOUTUBE_BYTES, length=size, unit="bytes")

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
        if not all(self._is_output(tenant, url, IMAGE, VIDEO, DOCUMENT) for url in media):
            raise ApiError(
                400,
                "media: Every entry must be the URL of a PNG or a PDF that this tenant rendered "
                'with "output": "url", or of a video that it uploaded, so it starts with '
                f"{self._outputs(tenant)}.",
            )

    def _check_cover(self, tenant: str, cover: str) -> None:
        if cover and not self._is_output(tenant, cover, IMAGE):
            raise ApiError(
                400,
                'cover: It must be the URL of a PNG that this tenant rendered with "output": '
                f'"url", so it starts with {self._outputs(tenant)}.',
            )

    def _check_media(
        self,
        media: Sequence[str],
        cover: str,
        alt_texts: Sequence[str],
        channels: Sequence[str],
    ) -> None:
        shows = _kind_of(media)
        if any(alt_texts):
            _check_goes_there("alt_texts", channels)
            if shows != IMAGES:
                raise ApiError(
                    400, f"alt_texts: Only images have them, and this post shows {shows}."
                )
        if cover and shows != A_VIDEO:
            raise ApiError(
                400,
                f"cover: Only a video has one, and this post shows {shows}. An empty text removes "
                "it.",
            )
        if shows != IMAGES and len(media) > 1:
            raise ApiError(400, f"media: A post with {shows} shows nothing else.")
        if shows == A_PDF and set(channels) != {LINKEDIN}:
            raise ApiError(
                400, "media: Only LinkedIn takes a PDF, so such a post can go nowhere else."
            )
        if shows == IMAGES and YOUTUBE in channels:
            raise ApiError(400, "media: YouTube takes a video only, and this post shows images.")
        if shows == IMAGES and LINKEDIN in channels and len(media) > 1:
            raise ApiError(
                400,
                "media: LinkedIn takes one image. It shows a carousel as a PDF, in a post of its "
                "own that goes to LinkedIn alone.",
            )
        if alt_texts and len(alt_texts) != len(media):
            raise ApiError(
                400,
                f"alt_texts: Give one per image, so {len(media)} in this post, and an empty text "
                "for an image without one.",
            )

    def _check_tiktok(self, post: Post, media: Sequence[str]) -> None:
        options, shows = post.tiktok, _kind_of(media)
        if options is None:
            return
        if shows == A_VIDEO and options.privacy != PUBLIC:
            raise ApiError(
                400,
                f'tiktok.privacy: A video can only be "{PUBLIC}" there. TikTok lets no app choose '
                "for one.",
            )
        if options.paid_partnership and options.privacy == PRIVATE:
            raise ApiError(
                400, "tiktok.paid_partnership: TikTok does not take one in a private post."
            )
        if options.cover_at is not None and shows != A_VIDEO:
            raise ApiError(400, "tiktok.cover_at: Only a video has a cover.")
        limit = MAX_TIKTOK_CHARS if shows == A_VIDEO else MAX_TIKTOK_CHARS_WITH_IMAGES
        length, unit = utf16_length(post.text), f"characters with {shows}"
        _check_length("text", post.text, TIKTOK, limit, length=length, unit=unit)

    def _check_video(self, post: Post) -> None:
        """What single channels do not take. The limits of Instagram are the widest, and
        contentgun-assets checks them when a video is uploaded."""
        if post.video is None:
            return
        for channel, limits in VIDEO_LIMITS.items():
            if channel in _channels(post) and (reason := limits(post.video)) is not None:
                raise ApiError(
                    400,
                    f"media: {NAMES[channel]} takes a video {reason}. It can go to another "
                    "channel.",
                )
        if post.tiktok is not None and (post.tiktok.cover_at or 0) > post.video.seconds:
            raise ApiError(
                400, f"tiktok.cover_at: The video ends after {post.video.seconds:g} seconds."
            )


def _beyond_facebook(video: Medium) -> str | None:
    shorter, longer = sorted((video.width, video.height))
    if video.seconds > MAX_FACEBOOK_SECONDS:
        return f"of at most {MAX_FACEBOOK_SECONDS} seconds, and this one has {video.seconds:g}"
    if longer / shorter > FACEBOOK_RATIO * (1 + RATIO_TOLERANCE):
        return f"from 9:16 to 16:9 only, and this one has {_size(video)}"
    if shorter < MIN_FACEBOOK_SIDE:
        return (
            f"of at least {MIN_FACEBOOK_SIDE} pixels on the shorter side, and this one has "
            f"{_size(video)}"
        )
    return None


def _beyond_tiktok(video: Medium) -> str | None:
    if video.seconds > MAX_TIKTOK_SECONDS:
        return f"of at most {MAX_TIKTOK_SECONDS} seconds, and this one has {video.seconds:g}"
    if min(video.width, video.height) < MIN_TIKTOK_SIDE:
        return (
            f"of at least {MIN_TIKTOK_SIDE} pixels on the shorter side, and this one has "
            f"{_size(video)}"
        )
    return None


def _beyond_linkedin(video: Medium) -> str | None:
    shorter, longer = sorted((video.width, video.height))
    if longer / shorter > LINKEDIN_RATIO:
        return f"from 1:2.4 to 2.4:1 only, and this one has {_size(video)}"
    return None


VIDEO_LIMITS = {
    FACEBOOK: _beyond_facebook,
    TIKTOK: _beyond_tiktok,
    LINKEDIN: _beyond_linkedin,
}


def _size(video: Medium) -> str:
    return f"{video.width} x {video.height} pixels"


def _check_goes_there(field: str, channels: Sequence[str]) -> None:
    takers = ONLY_ON[field]
    if not set(takers) & set(channels):
        *others, last = [NAMES[channel] for channel in takers]
        named = f"{', '.join(others)} and {last} take" if others else f"{last} takes"
        raise ApiError(400, f"{field}: Only {named} this, and the post does not go there.")


def _check_length(
    field: str,
    text: str,
    channel: str,
    limit: int,
    *,
    length: int | None = None,
    unit: str = "characters",
) -> None:
    """length is how long the platform takes the text for, if that is not its characters."""
    length = len(text) if length is None else length
    if length > limit:
        counted = "this text has" if length == len(text) else "by its count this text has"
        raise ApiError(
            400, f"{field}: {NAMES[channel]} takes at most {limit} {unit}, and {counted} {length}."
        )


def _options(
    channels: Sequence[str],
    given: Mapping[str, Mapping[str, Any] | None],
    before: Post | None = None,
) -> dict[str, Any]:
    """The settings for single channels, for each one that the post goes to: those that are given,
    those that it had before, or the defaults."""
    options = {}
    for channel, kind in OPTIONS.items():
        settings = given[channel]
        if channel not in channels:
            if settings is not None:
                raise ApiError(
                    400,
                    f"{channel}: These are settings for {NAMES[channel]}, and the post does not go "
                    "there.",
                )
            options[channel] = None
        elif settings is not None:
            options[channel] = kind(**settings)
        else:
            options[channel] = (before and getattr(before, channel)) or kind()
    return options


def _kind_of(media: Sequence[str]) -> str:
    """What a post shows, as an error calls it."""
    if any(is_video(url) for url in media):
        return A_VIDEO
    return A_PDF if any(is_document(url) for url in media) else IMAGES


def _needs_jpeg(channels: Sequence[str], media: Sequence[str]) -> bool:
    """TikTok takes no PNG as an image of a post, only as the cover of a video."""
    return TIKTOK in channels and _kind_of(media) == IMAGES


def _channels(post: Post) -> list[str]:
    return [target.channel for target in post.targets]


def _targets(channels: Sequence[str]) -> tuple[Target, ...]:
    return tuple(Target(channel) for channel in dict.fromkeys(channels))


def _names(media: Sequence[str], cover: str) -> dict[str, str]:
    """What an error calls each file of a post."""
    shows, names = _kind_of(media), {}
    for number, url in enumerate(media, start=1):
        one = {A_VIDEO: "The video", A_PDF: "The PDF"}.get(shows, f"Image {number}")
        names.setdefault(url, f"media: {one}")
    return names | ({cover: "cover: The image"} if cover else {})


def _media(
    kept: Mapping[str, Medium], sources: Sequence[str], alt_texts: Sequence[str]
) -> tuple[Medium, ...]:
    """The kept media in their order, with their alt texts, or without any when there are none."""
    texts = alt_texts or [""] * len(sources)
    return tuple(
        replace(kept[source], alt_text=text) for source, text in zip(sources, texts, strict=True)
    )

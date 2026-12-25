"""The posts of a tenant as a calendar, in the iCalendar format of RFC 5545."""

import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime

from app.store import FAILED, UNKNOWN, Post, Target
from app.times import DAY_S

PAST_S = 90 * DAY_S
EVENT_S = 15 * 60
TITLE_CHARS = 80
LINE_BYTES = 75
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _moment(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y%m%dT%H%M%SZ")


def _escaped(text: str) -> str:
    text = CONTROL_CHARS.sub("", text)
    for char in "\\;,":
        text = text.replace(char, f"\\{char}")
    return text.replace("\n", "\\n")


def _folded(line: str) -> str:
    """A line of the calendar, continued on the next one after 75 bytes, never within a
    character."""
    parts, size = [], 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > LINE_BYTES:
            parts.append("\r\n ")
            size = 1
        parts.append(char)
        size += width
    return "".join([*parts, "\r\n"])


def _summary(post: Post) -> str:
    title = post.title
    if len(title) > TITLE_CHARS:
        title = f"{title[: TITLE_CHARS - 1].rstrip()}…"
    channels = [
        f"{target.channel.capitalize()} {target.status}"
        if target.status in (FAILED, UNKNOWN)
        else target.channel.capitalize()
        for target in post.targets
    ]
    return f"{title} ({', '.join(channels)})"


def _state(target: Target) -> str:
    detail = target.permalink or target.error
    state = f"{target.channel.capitalize()}: {target.status}"
    return f"{state}, {detail}" if detail else state


def _event(post: Post) -> Iterator[str]:
    states = "\n".join(_state(target) for target in post.targets)
    media = "\n".join(medium.url for medium in post.media)
    comment = [f"First comment: {post.first_comment}"] if post.first_comment else []
    description = "\n\n".join((post.text, *comment, states, media))
    yield "BEGIN:VEVENT"
    yield f"UID:{post.id}"
    yield f"DTSTAMP:{_moment(post.updated_at)}"
    yield f"LAST-MODIFIED:{_moment(post.updated_at)}"
    yield f"DTSTART:{_moment(post.publish_at)}"
    yield f"DTEND:{_moment(post.publish_at + EVENT_S)}"
    yield f"SUMMARY:{_escaped(_summary(post))}"
    yield f"DESCRIPTION:{_escaped(description)}"
    yield "TRANSP:TRANSPARENT"
    yield "END:VEVENT"


def calendar(name: str, posts: Iterable[Post]) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ContentGun//contentgun-publish//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_escaped(name)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]
    for post in posts:
        lines.extend(_event(post))
    lines.append("END:VCALENDAR")
    return "".join(_folded(line) for line in lines)

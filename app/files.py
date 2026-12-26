"""The files of a post: what each one is, and reading them for a platform that does not fetch them
itself."""

import re
from typing import NoReturn

import httpx

from app.channel import CONNECT_TIMEOUT_S, ChannelError

VIDEO_SUFFIX = ".mp4"
DOCUMENT_SUFFIX = ".pdf"
TIMEOUT_S = 60.0
CONTENT_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)")


def is_video(url: str) -> bool:
    return url.endswith(VIDEO_SUFFIX)


def is_document(url: str) -> bool:
    return url.endswith(DOCUMENT_SUFFIX)


async def read(
    client: httpx.AsyncClient, url: str, failure: type[ChannelError] = ChannelError
) -> bytes:
    """A whole file. A video is too long for that and is read in parts."""
    try:
        response = await client.get(url, follow_redirects=True, timeout=_timeout())
    except httpx.RequestError:
        _fail(failure)
    if not response.is_success:
        _fail(failure, response.status_code)
    return response.content


async def read_part(client: httpx.AsyncClient, url: str, first: int, last: int) -> bytes:
    """The bytes of a file from first up to and including last."""
    part, _ = await _part_and_size(client, url, first, last)
    return part


async def size_of(client: httpx.AsyncClient, url: str) -> int:
    _, size = await _part_and_size(client, url, 0, 0)
    return size


async def _part_and_size(
    client: httpx.AsyncClient, url: str, first: int, last: int
) -> tuple[bytes, int]:
    # Compressed, a part would have another length than the one that was asked for.
    headers = {"Range": f"bytes={first}-{last}", "Accept-Encoding": "identity"}
    try:
        async with client.stream(
            "GET", url, headers=headers, follow_redirects=True, timeout=_timeout()
        ) as response:
            if not response.is_success:
                _fail(ChannelError, response.status_code)
            told = CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
            # Checked before the body is read: without a range it is the whole video.
            if response.status_code != 206 or told is None:
                raise ChannelError("The storage does not deliver the file in parts.")
            part = await response.aread()
    except httpx.RequestError:
        _fail(ChannelError)
    start, end, size = map(int, told.groups())
    if (start, end) != (first, last) or len(part) != last - first + 1:
        raise ChannelError("The storage has delivered another part of the file.", temporary=True)
    return part, size


def _timeout() -> httpx.Timeout:
    return httpx.Timeout(TIMEOUT_S, connect=CONNECT_TIMEOUT_S)


def _fail(failure: type[ChannelError], status: int | None = None) -> NoReturn:
    message = "The file could not be fetched from the storage"
    if status is None:
        raise failure(f"{message}.", temporary=True) from None
    raise failure(f"{message} (HTTP {status}).", temporary=status >= 500)

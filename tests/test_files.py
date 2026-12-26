import httpx
import pytest

from app import channel, files
from app.channel import ChannelError

URL = "https://files.example/p/acme/1/video.mp4"
DATA = bytes(range(256)) * 4


class Unread(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise AssertionError("The whole file was read.")
        yield b""


@pytest.fixture
async def client(platforms):
    platforms.storage.files[URL] = DATA
    async with channel.new_client() as opened:
        yield opened


async def test_a_part_of_a_file_is_what_was_asked_for(client, platforms):
    assert await files.read_part(client, URL, 256, 299) == DATA[256:300]
    assert await files.size_of(client, URL) == len(DATA)
    assert platforms.storage.bodies("part") == ["bytes=256-299", "bytes=0-0"]
    for call in platforms.storage.calls:
        assert call.request.headers["accept-encoding"] == "identity"
        assert "authorization" not in call.request.headers


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, stream=Unread()),
        httpx.Response(206, stream=Unread()),
        httpx.Response(206, stream=Unread(), headers={"Content-Range": "bytes 0-9/*"}),
    ],
)
async def test_a_storage_without_parts_is_told_before_the_file_is_read(client, platforms, answer):
    platforms.storage.answer("part", answer)
    with pytest.raises(ChannelError) as failure:
        await files.read_part(client, URL, 0, 9)
    assert failure.value.message == "The storage does not deliver the file in parts."
    assert failure.value.temporary is False


@pytest.mark.parametrize(
    ("told", "data"),
    [("bytes 1-9/1024", DATA[1:10]), ("bytes 0-8/1024", DATA[:9]), ("bytes 0-9/1024", DATA[:9])],
)
async def test_another_part_is_not_taken_for_the_one_asked_for(client, platforms, told, data):
    answer = httpx.Response(206, content=data, headers={"Content-Range": told})
    platforms.storage.answer("part", answer)
    with pytest.raises(ChannelError, match="has delivered another part of the file") as failure:
        await files.read_part(client, URL, 0, 9)
    assert failure.value.temporary is True


@pytest.mark.parametrize("kind", ["file", "part"])
@pytest.mark.parametrize(
    ("answer", "message", "temporary"),
    [
        (httpx.Response(404), "from the storage (HTTP 404).", False),
        (httpx.Response(503), "from the storage (HTTP 503).", True),
        (httpx.ConnectError(f"no route to {URL}"), "from the storage.", True),
        (httpx.ReadTimeout(""), "from the storage.", True),
    ],
)
async def test_a_file_that_cannot_be_fetched_is_told_without_its_url(
    client, platforms, kind, answer, message, temporary
):
    platforms.storage.answer(kind, answer)
    reading = files.read(client, URL) if kind == "file" else files.read_part(client, URL, 0, 9)
    with pytest.raises(ChannelError) as failure:
        await reading
    assert failure.value.message == f"The file could not be fetched {message}"
    assert (failure.value.temporary, failure.value.unclear) == (temporary, False)

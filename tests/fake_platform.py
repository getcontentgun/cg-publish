import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

import httpx

PICTURE = b"the bytes of a picture"


@dataclass(frozen=True)
class Call:
    """One request, with the kind that the fake gives it."""

    kind: str
    path: str
    body: Any
    request: httpx.Request


class FakePlatform:
    """What the fakes of the platforms have in common. Each one records every request, and answers
    with what answer() queued for that kind of request before it answers as the platform does when
    all is well."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.slept: list[float] = []
        self._queued: dict[str, list[httpx.Response | Exception]] = defaultdict(list)
        self._held: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self._lost: Counter[str] = Counter()

    def answer(self, kind: str, *answers: httpx.Response | Exception) -> None:
        self._queued[kind].extend(answers)

    def hold(self, kind: str) -> tuple[asyncio.Event, asyncio.Event]:
        """Lets requests of a kind wait. The first event says that one has come in, setting the
        second one lets them go on."""
        self._held[kind] = asyncio.Event(), asyncio.Event()
        return self._held[kind]

    def lose(self, kind: str, times: int = 1) -> None:
        """The next requests of a kind do their work, but their answers get lost."""
        self._lost[kind] = times

    @property
    def kinds(self) -> list[str]:
        return [call.kind for call in self.calls]

    def bodies(self, kind: str) -> list[Any]:
        return [call.body for call in self.calls if call.kind == kind]

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        await asyncio.sleep(0)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        call = self._read(request)
        self.calls.append(call)
        if call.kind in self._held:
            arrived, go_on = self._held[call.kind]
            arrived.set()
            await go_on.wait()
        if self._queued[call.kind]:
            queued = self._queued[call.kind].pop(0)
            if isinstance(queued, Exception):
                raise queued
            return queued
        response = self._respond(call)
        if self._lost[call.kind]:
            self._lost[call.kind] -= 1
            raise httpx.ReadTimeout("no answer")
        return response

    def _read(self, request: httpx.Request) -> Call:
        raise NotImplementedError

    def _respond(self, call: Call) -> httpx.Response:
        raise NotImplementedError


class FakeStorage(FakePlatform):
    """The files that contentgun-assets keeps. A request for a range is a part, and its body says
    which one."""

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[str, bytes] = {}

    def _read(self, request: httpx.Request) -> Call:
        wanted = request.headers.get("range")
        return Call("file" if wanted is None else "part", str(request.url), wanted, request)

    def _respond(self, call: Call) -> httpx.Response:
        data = self.files.get(call.path, PICTURE)
        if call.kind == "file":
            return httpx.Response(200, content=data)
        first, last = map(int, call.body.removeprefix("bytes=").split("-"))
        last = min(last, len(data) - 1)
        headers = {"Content-Range": f"bytes {first}-{last}/{len(data)}"}
        return httpx.Response(206, content=data[first : last + 1], headers=headers)

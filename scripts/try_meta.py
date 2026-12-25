"""Runs what the service does at Meta through the real Graph API.

With the page alone it only reads: what the token may do, and the numbers of the latest posts. With
images it also tries every field of a post, an image and a carousel, and with --video a reel.

Nothing becomes visible by default: on Instagram the containers are made but not published, on
Facebook the posts are made unpublished, a reel as a draft, and deleted again. With --publish the
image, the carousel and every reel go out on both accounts for everyone to see, with all fields, and
have to be deleted by hand.

Some things only a visible run can tell: the comment on Instagram, the invitation of a collaborator,
how a new reel gets out on Facebook, and there the AI label and the comment of a single image. The
hidden carousel gets both, which worked with v27.0 on 2026-12-25. For a comment, the token needs the
permissions instagram_manage_comments, pages_manage_engagement and pages_read_user_content, and its
user needs the task MODERATE on the page. The numbers need instagram_manage_insights and
read_insights.

It also tells whether Instagram takes a carousel of 11 slides, which is never published: one page of
Meta's docs allows 20, another one 10. Run it again before GRAPH_API_VERSION changes.

Usage: .venv/bin/python scripts/try_meta.py <page-id> [<image-url> <image-url> ...]
           [--video <video-url>] [--cover <image-url>] [--place <page-id>]
           [--collaborator <user-name>] [--text "..."] [--comment "..."]
           [--publish] [--graph-version v27.0]

The images and the videos are public URLs, such as two of render_card. --video can be given more
than once, and --cover is the cover of each of them. --place is the id of a Facebook page with an
address, --collaborator an Instagram account; without them these fields are left out. The token is
asked for, or read from stdin.
"""

import argparse
import asyncio
import itertools
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import meta  # noqa: E402
from app.admin import PAGE_ID, read_token  # noqa: E402
from app.config import settings  # noqa: E402

MANY_SLIDES = 11
ALT_TEXT = "A test image"
INDENT = " " * 8
# How long a draft may take to be processed, and a reel that is long out to say so.
DRAFT_S = 300.0
OUT_S = 60.0

Result = TypeVar("Result")
Additions = dict[str, Callable[[str], Awaitable[None]]]


class Report:
    """The lines about one flow, and whether everything that counts has worked."""

    def __init__(self, *lines: str):
        self.lines = [*lines]
        self.complete = True

    async def step(
        self, name: str, work: Awaitable[object], *, done: str = "added", counts: bool = True
    ) -> None:
        try:
            await work
            self.lines.append(f"{name}: {done}")
        except meta.GraphError as error:
            self.lines.append(f"{name}{'' if counts else ' (does not count)'}: {error.message}")
            self.complete = self.complete and not counts

    def told(self) -> str:
        text = f"\n{INDENT}".join(self.lines)
        if not self.complete:
            raise meta.GraphError(text)
        return text


async def permissions(graph: meta.Graph) -> list[str]:
    entries = await latest(graph, "me/permissions", "permission,status")
    return [entry["permission"] for entry in entries if entry.get("status") == "granted"]


async def tasks(graph: meta.Graph, page_id: str) -> list[str]:
    """What the user of the token may do on the page."""
    pages = await latest(graph, "me/accounts", "tasks,id")
    return [task for page in pages if page.get("id") == page_id for task in page.get("tasks", ())]


async def latest(graph: meta.Graph, path: str, fields: str) -> list[dict[str, Any]]:
    return (await graph.read_once(path, fields)).get("data", [])


async def listed(names: Awaitable[list[str]]) -> str:
    try:
        return ", ".join(sorted(await names)) or "none"
    except meta.GraphError as error:
        return f"unknown, {error.message}"


async def within(seconds: float, work: Awaitable[Result]) -> Result:
    try:
        async with asyncio.timeout(seconds):
            return await work
    except TimeoutError:
        raise meta.GraphError(f"No end after {seconds:g} seconds.") from None


async def attempt(name: str, flow: Awaitable[str]) -> bool:
    started = time.monotonic()
    try:
        state, outcome = "ok", await flow
    except meta.GraphError as error:
        state, outcome = "FAILED", error.message
    seconds = time.monotonic() - started
    print(f"{state:<{len(INDENT)}}{name} ({seconds:.0f} s): {outcome}", flush=True)
    return state == "ok"


def shown(numbers: meta.Numbers) -> str:
    return ", ".join(
        f"{name} {'-' if value is None else value}" for name, value in asdict(numbers).items()
    )


async def numbers_on_instagram(graph: meta.Graph, account_id: str) -> str:
    """The numbers of the latest post of every kind."""
    channel, newest = meta.Instagram(graph, account_id), {}
    for post in await latest(graph, f"{account_id}/media", "media_type,id"):
        newest.setdefault(post["media_type"], post["id"])
    report = Report()
    for kind, post_id in newest.items():
        report.lines.append(f"{kind}: {shown(await channel.numbers(post_id))}")
    return report.told() or "no post yet"


async def numbers_on_facebook(graph: meta.Graph, page_id: str) -> str:
    """The numbers of the latest post and of the latest reel, which is found the way the service
    finds a reel that has just gone out."""
    channel, report = meta.Facebook(graph, page_id), Report()
    for post in (await latest(graph, f"{page_id}/published_posts", "created_time,id"))[:1]:
        report.lines.append(f"post {post['id']}: {shown(await channel.numbers(post['id']))}")
    for reel in (await latest(graph, f"{page_id}/video_reels", "updated_time,id"))[:1]:
        post_id = await within(OUT_S, channel.outcome(reel["id"]))
        address = await channel.permalink(post_id) or "no permalink"
        report.lines.append(f"reel {reel['id']}: out as {post_id}, {address}")
        report.lines.append(f"reel {reel['id']}: {shown(await channel.numbers(post_id))}")
    return report.told() or "no post yet"


async def publish(
    channel: meta.Instagram | meta.Facebook, prepared: meta.Prepared, additions: Additions
) -> str:
    try:
        published_id = await channel.publish(prepared)
        if prepared.settles_later:
            published_id = await channel.outcome(prepared.container_id)
    except meta.GraphError as error:
        if not error.unclear:
            raise
        message = f"{error.message} It may be out all the same: look before another run."
        raise meta.GraphError(message, unclear=True) from None
    if published_id is None:
        return "published, but Meta named no id"
    address = await channel.permalink(published_id) or "no permalink"
    report = Report(f"published as {published_id}, {address}")
    for name, add in additions.items():
        await report.step(name, add(published_id))
    return report.told()


async def exists(graph: meta.Graph, item: str) -> bool:
    try:
        await graph.read(item, "id")
    except meta.GraphError:
        return False
    return True


async def make_hidden(graph: meta.Graph, prepared: meta.Prepared, additions: Additions) -> str:
    post = await graph.create(prepared.path, prepared.body | {"published": False})
    photos = [photo["media_fbid"] for photo in prepared.body.get("attached_media", ())]
    report = Report()
    # A photo that was not published has no post that could be changed or commented on.
    for name, add in (additions if photos else {}).items():
        await report.step(name, add(post))
    seen = [photo for photo in photos if await exists(graph, photo)]
    kept = []
    for item in (post, *photos):
        try:
            await graph.delete(item)
        except meta.GraphError as error:
            # Facebook can take the photos along with their post, and then refuses to delete them.
            if item not in seen or await exists(graph, item):
                kept.append(f"{item} was not deleted: {error.message}")
    outcome = "made unpublished" if kept else "made unpublished and deleted again"
    report.lines[:0] = [outcome, *kept]
    return report.told()


async def make_draft(
    graph: meta.Graph, channel: meta.Facebook, prepared: meta.Prepared, additions: Additions
) -> str:
    """A reel that nobody gets to see. The service adds the cover and the comment once a reel is
    out, so what else they do here is told and does not count."""
    video_id, report = prepared.container_id, Report()

    async def processed() -> None:
        if not await within(DRAFT_S, channel.gets_through(video_id, meta.PROCESSING)):
            raise meta.GraphError("Facebook did not come to an end with it.")

    if "cover" in additions:
        await report.step("cover before the draft", additions["cover"](video_id), counts=False)
    draft = replace(prepared, body=prepared.body | {"video_state": "DRAFT"})
    await report.step("draft", channel.publish(draft), done="made")
    await report.step("processing", processed(), done="done")
    for name, add in additions.items():
        await report.step(name, add(video_id), counts=name == "cover")
    await report.step(f"deletion of {video_id}", graph.delete(video_id), done="done")
    return report.told()


async def on_instagram(
    channel: meta.Instagram, content: meta.Content, comment: str, visible: bool
) -> str:
    try:
        prepared = await channel.prepare(content)
    except meta.GraphError as error:
        if content.video is None or not content.video.cover_url:
            raise
        report = Report(error.message)
        report.complete = False
        bare = replace(content, video=replace(content.video, cover_url=""))
        done = "the container is finished"
        await report.step("without the cover", channel.prepare(bare), done=done)
        return report.told()
    if not visible:
        return "the container is finished, nothing was published"
    additions = {"comment": lambda post: channel.comment(post, comment)}
    return await publish(channel, prepared, additions)


async def on_facebook(
    graph: meta.Graph, page_id: str, content: meta.Content, comment: str, visible: bool
) -> str:
    channel, video = meta.Facebook(graph, page_id), content.video
    prepared = await channel.prepare(content)
    additions: Additions = {}
    if video is None:
        additions["AI label"] = channel.label
    elif video.cover_url:
        additions["cover"] = lambda _: channel.cover(prepared.container_id, video.cover_url)
    additions["comment"] = lambda post: channel.comment(post, comment)
    if visible:
        return await publish(channel, prepared, additions)
    if video is None:
        return await make_hidden(graph, prepared, additions)
    return await make_draft(graph, channel, prepared, additions)


def flows(
    arguments: argparse.Namespace, graph: meta.Graph, as_page: meta.Graph, page: meta.Page
) -> Iterator[tuple[str, Awaitable[str]]]:
    """Every flow with its name, each of them made once the one before it is done."""
    urls, comment, visible = arguments.image_urls, arguments.comment, arguments.publish
    full = meta.Content(
        arguments.text,
        tuple(meta.Image(url, ALT_TEXT) for url in urls),
        ai_generated=True,
        collaborators=tuple(arguments.collaborators),
        place_id=arguments.place,
    )
    fields, many, shapes = {}, {}, {}
    if urls:
        plain = meta.Content(arguments.text, (meta.Image(urls[0]),))
        fields = {
            "alt text": replace(plain, images=full.images[:1]),
            "place": replace(plain, place_id=full.place_id),
            "AI label": replace(plain, ai_generated=True),
            "collaborators": replace(plain, collaborators=full.collaborators),
        }
        fields = {name: content for name, content in fields.items() if content != plain}
        slides = itertools.islice(itertools.cycle(urls), MANY_SLIDES)
        many = {f"{MANY_SLIDES} slides": replace(plain, images=tuple(map(meta.Image, slides)))}
        shapes = {"image": replace(full, images=full.images[:1]), "carousel": full}
    for number, url in enumerate(arguments.videos, start=1):
        video = meta.Video(url, arguments.cover)
        shapes[f"reel {number}"] = replace(full, images=(), video=video)

    if page.instagram_id is not None:
        instagram = meta.Instagram(graph, page.instagram_id)
        yield "Instagram, numbers", numbers_on_instagram(graph, page.instagram_id)
        for name, content in (fields | many).items():
            yield f"Instagram, {name}", on_instagram(instagram, content, comment, False)
        for name, content in shapes.items():
            yield f"Instagram, {name}", on_instagram(instagram, content, comment, visible)
    yield "Facebook, numbers", numbers_on_facebook(as_page, page.id)
    for name in ("alt text", "place"):
        if name in fields:
            hidden = on_facebook(as_page, page.id, fields[name], comment, False)
            yield f"Facebook, {name}", hidden
    for name, content in shapes.items():
        yield f"Facebook, {name}", on_facebook(as_page, page.id, content, comment, visible)


async def main(arguments: argparse.Namespace, token: str) -> int:
    async with meta.new_client() as client:
        graph = meta.Graph(client, version=arguments.graph_version, token=token)
        page = await meta.read_page(graph, arguments.page_id)
        print(f"Facebook: {page.name} ({page.id})")
        print(f"Instagram: {page.instagram_username} ({page.instagram_id})")
        print(f"Permissions of the token: {await listed(permissions(graph))}")
        print(f"Tasks on the page: {await listed(tasks(graph, page.id))}")
        as_page = await meta.as_page(graph, page.id)
        print(flush=True)
        results = [
            await attempt(name, flow) for name, flow in flows(arguments, graph, as_page, page)
        ]
    return 0 if all(results) else 1


def parse(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("page_id", metavar="page-id")
    parser.add_argument("image_urls", metavar="image-url", nargs="*", help="none, or two and more")
    parser.add_argument(
        "--video",
        action="append",
        default=[],
        dest="videos",
        metavar="<video-url>",
        help="an MP4 to make a reel of, as often as needed",
    )
    parser.add_argument("--cover", default="", metavar="<image-url>", help="a PNG for the reels")
    parser.add_argument("--place", default="", metavar="<page-id>", help="a page with an address")
    parser.add_argument(
        "--collaborator",
        action="append",
        default=[],
        dest="collaborators",
        metavar="<user-name>",
        help="an Instagram account to publish with, up to three times",
    )
    parser.add_argument("--text", default="ContentGun: a test of the publishing service.")
    parser.add_argument("--comment", default="ContentGun: a test of the first comment.")
    parser.add_argument("--publish", action="store_true", help="publish for everyone to see")
    parser.add_argument("--graph-version", default=settings.graph_api_version)
    arguments = parser.parse_intermixed_args(argv)
    if not PAGE_ID.fullmatch(arguments.page_id):
        parser.error("page-id must be the number of the Facebook page.")
    if arguments.place and not PAGE_ID.fullmatch(arguments.place):
        parser.error("--place must be the number of a Facebook page with an address.")
    if len(arguments.image_urls) == 1:
        parser.error("A carousel needs two images. Give at least two URLs, or none.")
    if arguments.cover and not arguments.videos:
        parser.error("--cover needs a --video.")
    if arguments.publish and not arguments.image_urls and not arguments.videos:
        parser.error("--publish needs images or a --video.")
    urls = [*arguments.image_urls, *arguments.videos, *filter(None, [arguments.cover])]
    if not all(url.startswith("https://") for url in urls):
        parser.error("Meta fetches the media itself. Give public https:// URLs.")
    return arguments


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format=f"{INDENT}%(message)s")
    try:
        sys.exit(asyncio.run(main(parse(), read_token())))
    except (RuntimeError, meta.GraphError) as error:
        sys.exit(f"try_meta: {error}")

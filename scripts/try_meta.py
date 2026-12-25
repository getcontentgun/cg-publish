"""Runs every field of a post, an image and a carousel through the real Graph API of Meta.

Nothing becomes visible by default: on Instagram the containers are made but not published, on
Facebook the posts are made unpublished and deleted again. With --publish the image and the carousel
go out on both accounts for everyone to see, with all fields, and have to be deleted by hand.

Some things only a visible run can tell: the comment on Instagram, the invitation of a collaborator,
and on Facebook the AI label and the comment of a single image. The hidden carousel gets both there,
which worked with v27.0 on 2026-12-25. For a comment, the token needs the permissions
instagram_manage_comments, pages_manage_engagement and pages_read_user_content, and its user needs
the task MODERATE on the page.

It also tells whether Instagram takes a carousel of 11 slides, which is never published: one page of
Meta's docs allows 20, another one 10. Run it again before GRAPH_API_VERSION changes.

Usage: .venv/bin/python scripts/try_meta.py <page-id> <image-url> <image-url> [<image-url> ...]
           [--place <page-id>] [--collaborator <user-name>] [--text "..."] [--comment "..."]
           [--publish] [--graph-version v27.0]

The images are public URLs, such as two of render_card. --place is the id of a Facebook page with an
address, --collaborator an Instagram account; without them these two fields are left out. The token
is asked for, or read from stdin.
"""

import argparse
import asyncio
import itertools
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import meta  # noqa: E402
from app.admin import PAGE_ID, read_token  # noqa: E402
from app.config import settings  # noqa: E402

MANY_SLIDES = 11
ALT_TEXT = "A test image"
INDENT = " " * 8

Additions = dict[str, Callable[[str], Awaitable[None]]]


async def permissions(graph: meta.Graph) -> list[str]:
    entries = (await graph.read_once("me/permissions", "permission,status")).get("data", ())
    return [entry["permission"] for entry in entries if entry.get("status") == "granted"]


async def tasks(graph: meta.Graph, page_id: str) -> list[str]:
    """What the user of the token may do on the page."""
    pages = (await graph.read_once("me/accounts", "tasks,id")).get("data", ())
    return [task for page in pages if page.get("id") == page_id for task in page.get("tasks", ())]


async def listed(names: Awaitable[list[str]]) -> str:
    try:
        return ", ".join(sorted(await names)) or "none"
    except meta.GraphError as error:
        return f"unknown, {error.message}"


async def attempt(name: str, flow: Awaitable[str]) -> bool:
    started = time.monotonic()
    try:
        state, outcome = "ok", await flow
    except meta.GraphError as error:
        state, outcome = "FAILED", error.message
    seconds = time.monotonic() - started
    print(f"{state:<{len(INDENT)}}{name} ({seconds:.0f} s): {outcome}", flush=True)
    return state == "ok"


async def add_to(post_id: str, additions: Additions) -> tuple[list[str], bool]:
    lines, complete = [], True
    for name, add in additions.items():
        try:
            await add(post_id)
            lines.append(f"{name}: added")
        except meta.GraphError as error:
            lines.append(f"{name}: {error.message}")
            complete = False
    return lines, complete


def told(lines: Sequence[str], complete: bool) -> str:
    text = f"\n{INDENT}".join(lines)
    if not complete:
        raise meta.GraphError(text)
    return text


async def publish(
    channel: meta.Instagram | meta.Facebook, prepared: meta.Prepared, additions: Additions
) -> str:
    try:
        published_id = await channel.publish(prepared)
    except meta.GraphError as error:
        if not error.unclear:
            raise
        message = f"{error.message} It may be out all the same: look before another run."
        raise meta.GraphError(message, unclear=True) from None
    if published_id is None:
        return "published, but Meta named no id"
    address = await channel.permalink(published_id) or "no permalink"
    lines, complete = await add_to(published_id, additions)
    return told([f"published as {published_id}, {address}", *lines], complete)


async def exists(graph: meta.Graph, item: str) -> bool:
    try:
        await graph.read(item, "id")
    except meta.GraphError:
        return False
    return True


async def make_hidden(graph: meta.Graph, prepared: meta.Prepared, additions: Additions) -> str:
    post = await graph.create(prepared.path, prepared.body | {"published": False})
    photos = [photo["media_fbid"] for photo in prepared.body.get("attached_media", ())]
    # A photo that was not published has no post that could be changed or commented on.
    lines, complete = await add_to(post, additions if photos else {})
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
    return told([outcome, *kept, *lines], complete)


async def on_instagram(
    channel: meta.Instagram, content: meta.Content, comment: str, visible: bool
) -> str:
    prepared = await channel.prepare(content)
    if not visible:
        return "the container is finished, nothing was published"
    additions = {"comment": lambda post: channel.comment(post, comment)}
    return await publish(channel, prepared, additions)


async def on_facebook(
    graph: meta.Graph, page_id: str, content: meta.Content, comment: str, visible: bool
) -> str:
    channel = meta.Facebook(graph, page_id)
    additions = {
        "AI label": channel.label,
        "comment": lambda post: channel.comment(post, comment),
    }
    prepared = await channel.prepare(content)
    if visible:
        return await publish(channel, prepared, additions)
    return await make_hidden(graph, prepared, additions)


async def main(arguments: argparse.Namespace, token: str) -> int:
    urls, comment, visible = arguments.image_urls, arguments.comment, arguments.publish
    plain = meta.Content(arguments.text, (meta.Image(urls[0]),))
    full = meta.Content(
        arguments.text,
        tuple(meta.Image(url, ALT_TEXT) for url in urls),
        ai_generated=True,
        collaborators=tuple(arguments.collaborators),
        place_id=arguments.place,
    )
    fields = {
        "alt text": replace(plain, images=full.images[:1]),
        "place": replace(plain, place_id=full.place_id),
        "AI label": replace(plain, ai_generated=True),
        "collaborators": replace(plain, collaborators=full.collaborators),
    }
    fields = {name: content for name, content in fields.items() if content != plain}
    shapes = {"image": replace(full, images=full.images[:1]), "carousel": full}
    many = tuple(meta.Image(url) for url in itertools.islice(itertools.cycle(urls), MANY_SLIDES))

    async with meta.new_client() as client:
        graph = meta.Graph(client, version=arguments.graph_version, token=token)
        page = await meta.read_page(graph, arguments.page_id)
        print(f"Facebook: {page.name} ({page.id})")
        print(f"Instagram: {page.instagram_username} ({page.instagram_id})")
        print(f"Permissions of the token: {await listed(permissions(graph))}")
        print(f"Tasks on the page: {await listed(tasks(graph, page.id))}")
        as_page = await meta.as_page(graph, page.id)
        print()

        results = []
        if page.instagram_id is not None:
            instagram = meta.Instagram(graph, page.instagram_id)
            hidden = fields | {f"{MANY_SLIDES} slides": replace(plain, images=many)}
            for name, content in hidden.items():
                flow = on_instagram(instagram, content, comment, False)
                results.append(await attempt(f"Instagram, {name}", flow))
            for name, content in shapes.items():
                flow = on_instagram(instagram, content, comment, visible)
                results.append(await attempt(f"Instagram, {name}", flow))
        for name in ("alt text", "place"):
            if name in fields:
                flow = on_facebook(as_page, page.id, fields[name], comment, False)
                results.append(await attempt(f"Facebook, {name}", flow))
        for name, content in shapes.items():
            flow = on_facebook(as_page, page.id, content, comment, visible)
            results.append(await attempt(f"Facebook, {name}", flow))
    return 0 if all(results) else 1


def parse(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("page_id", metavar="page-id")
    parser.add_argument("image_urls", metavar="image-url", nargs="+")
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
    arguments = parser.parse_args(argv)
    if not PAGE_ID.fullmatch(arguments.page_id):
        parser.error("page-id must be the number of the Facebook page.")
    if arguments.place and not PAGE_ID.fullmatch(arguments.place):
        parser.error("--place must be the number of a Facebook page with an address.")
    if len(arguments.image_urls) < 2:
        parser.error("A carousel needs two images. Give at least two URLs.")
    if not all(url.startswith("https://") for url in arguments.image_urls):
        parser.error("Meta fetches the images itself. Give public https:// URLs.")
    return arguments


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format=f"{INDENT}%(message)s")
    try:
        sys.exit(asyncio.run(main(parse(), read_token())))
    except (RuntimeError, meta.GraphError) as error:
        sys.exit(f"try_meta: {error}")

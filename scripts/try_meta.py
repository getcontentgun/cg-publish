"""Runs an image and a carousel through the real Graph API, on Instagram and on Facebook.

Nothing becomes visible by default: on Instagram the containers are made but not published, on
Facebook the posts are made unpublished and deleted again. With --publish both go out on both
accounts for everyone to see, and have to be deleted by hand.

It also tells whether Instagram takes a carousel of 11 slides, which is never published: one page of
Meta's docs allows 20, another one 10. Run it again before GRAPH_API_VERSION changes.

Usage: .venv/bin/python scripts/try_meta.py <page-id> <image-url> <image-url> [<image-url> ...]
           [--text "..."] [--publish] [--graph-version v27.0]

The images are public URLs, such as two of render_card. The token is asked for, or read from stdin.
"""

import argparse
import asyncio
import itertools
import logging
import sys
import time
from collections.abc import Awaitable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import meta  # noqa: E402
from app.admin import PAGE_ID, read_token  # noqa: E402
from app.config import settings  # noqa: E402

MANY_SLIDES = 11
INDENT = " " * 8


async def attempt(name: str, flow: Awaitable[str]) -> bool:
    started = time.monotonic()
    try:
        state, outcome = "ok", await flow
    except meta.GraphError as error:
        state, outcome = "FAILED", error.message
    seconds = time.monotonic() - started
    print(f"{state:<{len(INDENT)}}{name} ({seconds:.0f} s): {outcome}", flush=True)
    return state == "ok"


async def publish(channel: meta.Instagram | meta.Facebook, prepared: meta.Prepared) -> str:
    try:
        published_id = await channel.publish(prepared)
    except meta.GraphError as error:
        if not error.unclear:
            raise
        message = f"{error.message} It may be out all the same: look before another run."
        raise meta.GraphError(message, unclear=True) from None
    if published_id is None:
        return "published, but Meta named no id"
    return f"published as {published_id}, {await channel.permalink(published_id) or 'no permalink'}"


async def make_hidden(graph: meta.Graph, prepared: meta.Prepared) -> str:
    post = await graph.create(prepared.path, prepared.body | {"published": False})
    photos = [photo["media_fbid"] for photo in prepared.body.get("attached_media", ())]
    kept = []
    for item in (post, *photos):
        try:
            await graph.delete(item)
        except meta.GraphError as error:
            kept.append(f"{item} was not deleted: {error.message}")
    if not kept:
        return "made unpublished and deleted again"
    return f"\n{INDENT}".join(["made unpublished", *kept])


async def on_instagram(
    channel: meta.Instagram, text: str, image_urls: Sequence[str], visible: bool
) -> str:
    prepared = await channel.prepare(text, image_urls)
    if visible:
        return await publish(channel, prepared)
    return "the container is finished, nothing was published"


async def on_facebook(
    graph: meta.Graph, page_id: str, text: str, image_urls: Sequence[str], visible: bool
) -> str:
    channel = meta.Facebook(graph, page_id)
    prepared = await channel.prepare(text, image_urls)
    return await (publish(channel, prepared) if visible else make_hidden(graph, prepared))


async def main(arguments: argparse.Namespace, token: str) -> int:
    text, images, visible = arguments.text, arguments.image_urls, arguments.publish
    many = list(itertools.islice(itertools.cycle(images), MANY_SLIDES))
    async with meta.new_client() as client:
        graph = meta.Graph(client, version=arguments.graph_version, token=token)
        page = await meta.read_page(graph, arguments.page_id)
        print(f"Facebook: {page.name} ({page.id})")
        print(f"Instagram: {page.instagram_username} ({page.instagram_id})")
        as_page = await meta.as_page(graph, page.id)
        print()

        results = []
        if page.instagram_id is not None:
            instagram = meta.Instagram(graph, page.instagram_id)
            results += [
                await attempt(
                    "Instagram, image", on_instagram(instagram, text, images[:1], visible)
                ),
                await attempt(
                    "Instagram, carousel", on_instagram(instagram, text, images, visible)
                ),
                await attempt(
                    f"Instagram, {MANY_SLIDES} slides", on_instagram(instagram, text, many, False)
                ),
            ]
        results += [
            await attempt(
                "Facebook, image", on_facebook(as_page, page.id, text, images[:1], visible)
            ),
            await attempt(
                "Facebook, carousel", on_facebook(as_page, page.id, text, images, visible)
            ),
        ]
    return 0 if all(results) else 1


def parse(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("page_id", metavar="page-id")
    parser.add_argument("image_urls", metavar="image-url", nargs="+")
    parser.add_argument("--text", default="ContentGun: a test of the publishing service.")
    parser.add_argument("--publish", action="store_true", help="publish for everyone to see")
    parser.add_argument("--graph-version", default=settings.graph_api_version)
    arguments = parser.parse_args(argv)
    if not PAGE_ID.fullmatch(arguments.page_id):
        parser.error("page-id must be the number of the Facebook page.")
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

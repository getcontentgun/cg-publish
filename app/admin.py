"""The admin commands: python -m app.admin <command>. They run next to the service, on the same
database and with the same settings."""

import argparse
import asyncio
import getpass
import re
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from app import meta
from app.config import Settings, check, settings
from app.store import Connection, Store, open_store
from app.tenants import Tenant, Tenants, open_tenants

PAGE_ID = re.compile(r"[0-9]+")
MAIL_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
TOKEN = re.compile(r"[!-~]+")


def read_token() -> str:
    """A token of Meta from a hidden prompt, or from the first line of stdin when that is no
    terminal. It is no argument, because those are in the shell history and the process list."""
    try:
        line = (
            getpass.getpass("Meta token (stays hidden): ")
            if sys.stdin.isatty()
            else sys.stdin.readline()
        )
    except EOFError:
        line = ""
    token = line.strip()
    if not token:
        raise RuntimeError("No token came in. Enter it at the prompt, or pipe it into stdin.")
    if not TOKEN.fullmatch(token):
        raise RuntimeError("What came in is no token: it has spaces or special characters.")
    return token


def _known(tenants: Tenants, name: str) -> Tenant:
    tenant = tenants.find(name)
    if tenant is None:
        raise RuntimeError(f"No tenant is called {name!r}. Known are {', '.join(tenants.names)}.")
    return tenant


def _accounts(connection: Connection) -> str:
    return ", ".join(
        f"{channel.channel.capitalize()} {channel.name} ({channel.id})"
        for channel in connection.channels
    )


def _posts(count: int) -> str:
    return f"{count} scheduled post{'s' * (count != 1)}"


async def _read_page(config: Settings, page_id: str, token: str) -> meta.Page:
    async with meta.new_client() as client:
        graph = meta.Graph(client, version=config.graph_api_version, token=token)
        page = await meta.read_page(graph, page_id)
        await meta.as_page(graph, page_id)
        return page


def connect(
    arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store
) -> None:
    tenant = _known(tenants, arguments.tenant)
    if not PAGE_ID.fullmatch(arguments.page_id):
        raise RuntimeError("The page id must be the number of the Facebook page.")
    if not MAIL_ADDRESS.fullmatch(arguments.notify):
        raise RuntimeError("--notify must be a mail address.")
    token = read_token()
    page = asyncio.run(_read_page(config, arguments.page_id, token))
    connection = Connection(
        tenant=tenant.name,
        page_id=page.id,
        page_name=page.name,
        instagram_id=page.instagram_id,
        instagram_username=page.instagram_username,
        notify=arguments.notify,
        connected_at=int(time.time()),
    )
    before = store.connection(tenant.name)
    store.connect(connection, token)

    print(f"Connected {tenant.name}: {_accounts(connection)}.")
    if connection.instagram_id is None:
        print("Note: the token sees no Instagram account of this page, so there is only Facebook.")
    if not tenant.publish:
        print(f"Note: publishing is off for {tenant.name} until the tenants file switches it on.")
    waiting = store.scheduled_posts(tenant.name)
    if waiting and (before is None or before.channels != connection.channels):
        print(f"Note: {_posts(waiting)} of {tenant.name} will go to these accounts.")


def show(arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store) -> None:
    connections = {connection.tenant: connection for connection in store.connections()}
    for name in sorted({*connections, *tenants.enabled}):
        connection, tenant = connections.get(name), tenants.find(name)
        parts = []
        if connection is None:
            parts.append("not connected")
        else:
            connected = datetime.fromtimestamp(connection.connected_at, UTC).date()
            parts.append(_accounts(connection))
            parts.append(f"notifies {connection.notify}")
            parts.append(f"connected {connected}")
        if tenant is None:
            parts.append("not in the tenants file")
        else:
            parts.append(f"publishing is {'on' if tenant.publish else 'off'}")
        print(f"{name}: {'; '.join(parts)}")


def disconnect(
    arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store
) -> None:
    waiting = store.scheduled_posts(arguments.tenant)
    if not store.disconnect(arguments.tenant):
        raise RuntimeError(f"Tenant {arguments.tenant!r} is not connected.")
    print(f"Disconnected {arguments.tenant} and deleted its token.")
    if waiting:
        print(f"Note: {_posts(waiting)} of {arguments.tenant} will fail without a connection.")


def feed_url(
    arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store
) -> None:
    tenant = _known(tenants, arguments.tenant)
    token = store.feed_token(tenant.name, rotate=arguments.rotate)
    print(f"{config.public_files_url}/c/{token}.ics")


def backup(arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store) -> None:
    store.backup(arguments.file)
    print(f"Wrote {arguments.file}.")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.admin")
    commands = parser.add_subparsers(required=True, metavar="<command>")

    command = commands.add_parser("connect", help="connect the accounts of a tenant")
    command.description = (
        "Checks a System User Token of Meta and stores it with the Facebook page and the "
        "Instagram account of that page. The token is asked for, or read from stdin."
    )
    command.add_argument("tenant")
    command.add_argument("page_id", metavar="page-id", help="the number of the Facebook page")
    command.add_argument(
        "--notify", required=True, metavar="<mail>", help="who is told when a post fails"
    )
    command.set_defaults(run=connect)

    command = commands.add_parser("list", help="show the connected tenants")
    command.set_defaults(run=show)

    command = commands.add_parser("disconnect", help="delete the connection and the token")
    command.add_argument("tenant")
    command.set_defaults(run=disconnect)

    command = commands.add_parser("feed-url", help="print the secret calendar URL of a tenant")
    command.add_argument("tenant")
    command.add_argument("--rotate", action="store_true", help="replace the URL by a new one")
    command.set_defaults(run=feed_url)

    command = commands.add_parser("backup", help="copy the database while the service runs")
    command.add_argument("file", type=Path)
    command.set_defaults(run=backup)
    return parser


def main(argv: Sequence[str] | None = None, config: Settings = settings) -> int:
    arguments = _parser().parse_args(argv)
    try:
        check(config)
        tenants = open_tenants(config)
        store = open_store(config)
        try:
            arguments.run(arguments, config, tenants, store)
        finally:
            store.close()
    except (RuntimeError, meta.GraphError) as error:
        print(f"admin: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

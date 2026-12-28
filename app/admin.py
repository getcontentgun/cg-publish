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

from app import channel as channels
from app import meta
from app.accounts import open_apps
from app.channel import ChannelError, Tokens
from app.config import Settings, check, settings
from app.crypto import SealError
from app.store import CHANNELS, META, NAMES, YOUTUBE, Connection, Grant, Store, open_store
from app.tenants import Tenant, Tenants, open_tenants

PAGE_ID = re.compile(r"[0-9]+")
MAIL_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
TOKEN = re.compile(r"[!-~]+")
# What disconnect calls the connection that Instagram and Facebook share.
OF_META = "meta"
IN_THE_BROWSER = tuple(channel for channel in CHANNELS if channel not in META)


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


def _check_notify(address: str) -> None:
    if not MAIL_ADDRESS.fullmatch(address):
        raise RuntimeError("--notify must be a mail address.")


def _accounts(connection: Connection | Grant) -> str:
    return ", ".join(
        f"{NAMES[channel.channel]} {channel.name} ({channel.id})" for channel in connection.channels
    )


def _day(seconds: int) -> str:
    return str(datetime.fromtimestamp(seconds, UTC).date())


def _described(connection: Connection | Grant) -> list[str]:
    parts = [
        _accounts(connection),
        f"notifies {connection.notify}",
        f"connected {_day(connection.connected_at)}",
    ]
    if isinstance(connection, Grant):
        if connection.ended_at is not None:
            day = _day(connection.kept_until)
            parts.append(f"its consent has ended, so it is deleted on {day}")
        elif connection.until is not None:
            parts.append(f"lasts until {_day(connection.until)}")
    return parts


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'s' * (number != 1)}"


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
    _check_notify(arguments.notify)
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
    waiting = store.scheduled_posts(tenant.name, META)
    if waiting and (before is None or before.channels != connection.channels):
        posts = _count(waiting, "scheduled post")
        print(f"Note: {posts} of {tenant.name} will go to these accounts.")


def link(arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store) -> None:
    tenant, channel = _known(tenants, arguments.tenant), arguments.channel
    _check_notify(arguments.notify)
    if channel not in config.apps:
        raise RuntimeError(
            f"This service has no app at {NAMES[channel]}. Its id and its secret are missing in "
            "the settings."
        )
    made = store.new_link(tenant.name, channel, arguments.notify, int(time.time()))
    print(
        f"Whoever opens this link and agrees at {NAMES[channel]} connects their account to "
        f"{tenant.name}. It works once and until {_day(made.expires_at)}:"
    )
    print(config.connect_url(channel, made.state))
    if not tenant.publish:
        print(f"Note: publishing is off for {tenant.name} until the tenants file switches it on.")


def show(arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store) -> None:
    for name in sorted({*store.connected(), *tenants.enabled}):
        tenant = tenants.find(name)
        parts = [
            part for connection in store.connections(name) for part in _described(connection)
        ] or ["not connected"]
        if tenant is None:
            parts.append("not in the tenants file")
        else:
            parts.append(f"publishing is {'on' if tenant.publish else 'off'}")
        print(f"{name}: {'; '.join(parts)}")


def disconnect(
    arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store
) -> None:
    tenant, chosen = arguments.tenant, arguments.channel
    ended = []
    if chosen in (None, OF_META) and store.disconnect(tenant):
        print(f"Disconnected {tenant} and deleted its token.")
        ended.extend(META)
    for grant in store.grants(tenant):
        if chosen in (None, grant.channel):
            _withdraw(grant, config, store)
            ended.append(grant.channel)
    if not ended:
        to = "" if chosen is None else f" to {NAMES.get(chosen, 'Meta')}"
        raise RuntimeError(f"Tenant {tenant!r} is not connected{to}.")
    waiting = store.scheduled_posts(tenant, ended)
    if waiting:
        posts = _count(waiting, "scheduled post")
        print(f"Note: {posts} of {tenant} will fail without a connection.")


def _withdraw(grant: Grant, config: Settings, store: Store) -> None:
    """Deletes an account that was connected in the browser, and ends the consent at its platform
    as well."""
    tokens, reason = _tokens(grant, store)
    store.withdraw(grant.tenant, grant.channel)
    print(f"Disconnected {NAMES[grant.channel]} of {grant.tenant} and deleted its tokens.")
    if grant.channel == YOUTUBE:
        print("The service deletes the ids of its videos as well, so there are no more numbers.")
    _end_consent(grant, tokens, reason, config)


def _tokens(grant: Grant, store: Store) -> tuple[Tokens | None, str | None]:
    """The tokens of an account, or why they cannot be read."""
    try:
        return store.tokens(grant.tenant, grant.channel), None
    except SealError as error:
        return None, str(error)


def _end_consent(grant: Grant, tokens: Tokens | None, reason: str | None, config: Settings) -> None:
    """Ends the consent at a platform with the tokens that were deleted here, or says why it is
    still there."""
    name = NAMES[grant.channel]

    async def revoke() -> None:
        async with channels.new_client() as client:
            await open_apps(config, client, time.time)[grant.channel].revoke(tokens)

    if grant.channel not in config.apps:
        reason = f"This service has no app at {name} any more."
    if reason is None:
        try:
            asyncio.run(revoke())
        except ChannelError as error:
            reason = error.message
    if reason is not None:
        print(f"Note: the consent at {name} is still there, its owner can end it. {reason}")


def delete(arguments: argparse.Namespace, config: Settings, tenants: Tenants, store: Store) -> None:
    tenant = arguments.tenant
    rows = store.rows_of(tenant)
    if not any(rows.values()):
        raise RuntimeError(f"Nothing is stored about {tenant!r}.")
    print(f"This deletes everything that is stored about {tenant}:")
    for connection in store.connections(tenant):
        print(f"- {'; '.join(_described(connection))}")
    if rows["posts"]:
        waiting = store.scheduled_posts(tenant)
        lost = f", {waiting} of them scheduled, which will not go out" if waiting else ""
        print(f"- {_count(rows['posts'], 'post')}{lost}")
    if rows["feeds"]:
        print("- the URL of its calendar")
    if rows["links"]:
        print(f"- {_count(rows['links'], 'link')} to connect an account")
    print("What is out on the platforms stays there.")
    print(f"Type {tenant} to delete it: ", end="", flush=True)
    if sys.stdin.readline().strip() != tenant:
        raise RuntimeError("That is not its name, so nothing was deleted.")

    grants = [(grant, *_tokens(grant, store)) for grant in store.grants(tenant)]
    store.delete_tenant(tenant)
    print(f"Deleted everything about {tenant}.")
    for grant, tokens, reason in grants:
        _end_consent(grant, tokens, reason, config)
    print(
        'Next, see "Deleting a tenant" in docs/server-setup.md of contentgun-infra:\n'
        f"- bin/tenant remove {tenant} in contentgun-templates takes it out of the tenants file "
        "and deletes its files\n"
        "- bin/backup --delete-older in contentgun-infra deletes the older backups, which still "
        "have all of it"
    )
    store.compact()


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

    command = commands.add_parser("link", help="print the link that connects an account")
    command.description = (
        "For the channels whose accounts are connected in the browser. Whoever has the link can "
        "connect an account to the tenant, once. A new link replaces the one before it."
    )
    command.add_argument("tenant")
    command.add_argument("channel", choices=IN_THE_BROWSER)
    command.add_argument(
        "--notify", required=True, metavar="<mail>", help="who is told when a post fails"
    )
    command.set_defaults(run=link)

    command = commands.add_parser("list", help="show the connected tenants")
    command.set_defaults(run=show)

    command = commands.add_parser("disconnect", help="delete connections and their tokens")
    command.add_argument("tenant")
    command.add_argument(
        "channel",
        nargs="?",
        choices=(OF_META, *IN_THE_BROWSER),
        help="this one alone; meta is Instagram and Facebook",
    )
    command.set_defaults(run=disconnect)

    command = commands.add_parser("delete", help="delete everything about a tenant")
    command.description = (
        "Shows what is stored about a tenant, asks for its name, and deletes all of it: accounts "
        "and their tokens, posts, the calendar URL and open links. What is out on the platforms "
        "stays there."
    )
    command.add_argument("tenant")
    command.set_defaults(run=delete)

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
    except (RuntimeError, ChannelError) as error:
        print(f"admin: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

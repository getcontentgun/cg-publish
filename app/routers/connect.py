"""The only pages of the service that people see: the way to a platform and back, on which the owner
of an account connects it."""

import logging
import re
from html import escape

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.accounts import Accounts
from app.channel import ChannelError, NoAccount, NotAgreed
from app.store import NAMES, Link, Store

logger = logging.getLogger(__name__)

router = APIRouter()

ERROR_CODE = re.compile(r"[a-z_]{1,64}")
# The addresses hold the secret of the link, and on the way back the code of the platform as well.
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

CONNECTED = (
    "{channel} ist verbunden",
    "ContentGun kann jetzt auf dem Account {account} veröffentlichen. Sie können dieses Fenster "
    "schließen.",
    "{channel} is connected",
    "ContentGun can now publish to the account {account}. You can close this window.",
)
GONE = (
    "Dieser Link gilt nicht mehr",
    "Er ist abgelaufen oder wurde schon benutzt. Ist der Account noch nicht verbunden, lassen Sie "
    "sich bitte einen neuen Link schicken.",
    "This link no longer works",
    "It has expired or was used already. If the account is not connected yet, please ask for a new "
    "link.",
)
REFUSED = (
    "Der Account ist nicht verbunden",
    "Die Zustimmung bei {channel} fehlt. Ohne sie kann ContentGun dort nichts veröffentlichen.",
    "The account is not connected",
    "The consent at {channel} is missing. Without it, ContentGun cannot publish anything there.",
)
INCOMPLETE = (
    "Der Account ist nicht verbunden",
    "ContentGun braucht alle Berechtigungen, die {channel} anzeigt. Bitte lassen Sie sie "
    "eingeschaltet.",
    "The account is not connected",
    "ContentGun needs every permission that {channel} shows. Please leave them switched on.",
)
NO_CHANNEL = (
    "Dieses Konto hat keinen Kanal",
    "Zu dem Google-Konto gehört kein {channel}-Kanal. Bitte legen Sie bei {channel} einen an, oder "
    "wählen Sie ein anderes Konto.",
    "This account has no channel",
    "The Google account has no {channel} channel. Please create one at {channel}, or choose "
    "another account.",
)
BROKEN = (
    "Das hat nicht geklappt",
    "Die Anmeldung bei {channel} ist fehlgeschlagen. Bitte versuchen Sie es in ein paar Minuten "
    "noch einmal.",
    "That did not work",
    "The sign-in at {channel} failed. Please try again in a few minutes.",
)

PAGE = """\
<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · ContentGun</title>
<style>
:root {{ color-scheme: light dark; --text: #1e2a36; --line: #c9d1d8; --accent: #a35f00;
  --background: #f6f4ef; --card: #ffffff; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --text: #f3efe6; --line: #3a4652; --accent: #f2b33d; --background: #141c24;
    --card: #1e2a36; }} }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
  padding: 24px 16px; background: var(--background); color: var(--text);
  font: 17px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ width: 100%; max-width: 28rem; background: var(--card); border: 1px solid var(--line);
  border-radius: 12px; padding: 28px 24px; }}
.brand {{ margin: 0 0 8px; font-weight: 700; color: var(--accent); }}
h1, h2 {{ margin: 0 0 16px; font-size: 1.4rem; line-height: 1.25; }}
section + section {{ margin-top: 24px; padding-top: 24px; border-top: 1px solid var(--line); }}
h2 {{ font-size: 1.1rem; }}
p {{ overflow-wrap: anywhere; }}
a {{ color: var(--accent); }}
</style>
</head>
<body>
<main>
<p class="brand">ContentGun</p>
<section>
<h1>{title}</h1>
<p>{text}</p>
{again}</section>
<section lang="en">
<h2>{english_title}</h2>
<p>{english_text}</p>
{english_again}</section>
</main>
</body>
</html>
"""


@router.get("/connect/{channel}/{state}")
async def leave(request: Request, channel: str, state: str) -> Response:
    """The link that python -m app.admin link prints. It leads on to the platform."""
    if _open_link(request, channel, state) is None:
        return _page(404, GONE)
    accounts: Accounts = request.app.state.accounts
    return RedirectResponse(accounts.apps[channel].consent_url(state), 302, HEADERS)


@router.get("/connect/{channel}")
@router.get("/connect/{channel}/")
async def return_from(
    request: Request,
    channel: str,
    state: str = "",
    code: str = "",
    auth_code: str = "",
    error: str = "",
) -> HTMLResponse:
    """Where the platform sends the owner of an account back to, with a code if they agreed, which
    TikTok's docs also call auth_code."""
    code = code or auth_code
    link = _open_link(request, channel, state)
    if link is None:
        return _page(404, GONE)
    if not code:
        reason = error if ERROR_CODE.fullmatch(error) else "no reason given"
        logger.info("No consent for tenant=%s channel=%s: %s", link.tenant, channel, reason)
        return _page(400, REFUSED, link)
    accounts: Accounts = request.app.state.accounts
    try:
        account = await accounts.apps[channel].sign_in(code)
    except ChannelError as failure:
        logger.warning(
            "Not connected tenant=%s channel=%s: %s", link.tenant, channel, failure.message
        )
        if isinstance(failure, NotAgreed):
            return _page(400, INCOMPLETE, link)
        if isinstance(failure, NoAccount):
            return _page(400, NO_CHANNEL, link)
        return _page(502, BROKEN, link)
    store: Store = request.app.state.store
    if not store.grant(link, account, int(request.app.state.clock())):
        return _page(404, GONE)
    logger.info("Connected tenant=%s channel=%s", link.tenant, channel)
    return _page(200, CONNECTED, link, account=account.name)


def _open_link(request: Request, channel: str, state: str) -> Link | None:
    """The link with this secret, as long as it can be used."""
    store: Store = request.app.state.store
    accounts: Accounts = request.app.state.accounts
    link = store.link(state)
    if link is None or link.channel != channel or channel not in accounts.apps:
        return None
    return link if link.expires_at > request.app.state.clock() else None


def _page(
    status: int, texts: tuple[str, str, str, str], link: Link | None = None, account: str = ""
) -> HTMLResponse:
    """A page in German and in English: nobody knows here which of the two they read. What did not
    work out can be tried again with the same link."""
    names = {"channel": "" if link is None else NAMES[link.channel], "account": account}
    title, text, english_title, english_text = (escape(line.format(**names)) for line in texts)
    again = english_again = ""
    if link is not None and status != 200:
        address = f"/connect/{link.channel}/{escape(link.state)}"
        again = f'<p><a href="{address}">Noch einmal versuchen</a></p>\n'
        english_again = f'<p><a href="{address}">Try again</a></p>\n'
    page = PAGE.format(
        title=title,
        text=text,
        again=again,
        english_title=english_title,
        english_text=english_text,
        english_again=english_again,
    )
    return HTMLResponse(page, status, HEADERS)

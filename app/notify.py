import asyncio
import logging
import smtplib
import ssl
from collections.abc import Mapping
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

from app.config import Settings
from app.store import (
    COMMENT,
    COVER,
    FAILED,
    LABEL,
    NAMES,
    PUBLISHED,
    UNKNOWN,
    Claim,
    Connection,
    Grant,
    Link,
)
from app.times import LOCAL_ZONE, local

logger = logging.getLogger(__name__)

TIMEOUT_S = 20
SMTP_PORTS = {"starttls": 587, "tls": 465}

FAILED_SUBJECT = "ContentGun: {channel}-Post nicht veröffentlicht / {channel} post not published"
FAILED_BODY = """\
Guten Tag,

dieser Post ist nicht auf {channel} erschienen:

  Post:      {title}
  ID:        {post_id}
  Account:   {account}
  Zeitpunkt: {when_de} ({zone})
  Meldung:   {error}

ContentGun versucht es nicht noch einmal. Soll der Post trotzdem erscheinen, legen Sie ihn bitte \
neu an.

--------------------

Hello,

this post did not go out on {channel}:

  Post:    {title}
  ID:      {post_id}
  Account: {account}
  Time:    {when_en} ({zone})
  Message: {error}

ContentGun does not try again. To publish the post after all, please create it again.
"""

UNKNOWN_SUBJECT = "ContentGun: Bitte {channel}-Post prüfen / Please check your {channel} post"
UNKNOWN_BODY = """\
Guten Tag,

bei diesem Post ist unklar, ob er auf {channel} erschienen ist:

  Post:      {title}
  ID:        {post_id}
  Account:   {account}
  Zeitpunkt: {when_de} ({zone})
  Meldung:   {error}

Bitte sehen Sie auf dem Account nach. ContentGun versucht es nicht noch einmal, damit nichts \
doppelt erscheint. Fehlt der Post dort, legen Sie ihn bitte neu an.

--------------------

Hello,

it is unclear whether this post went out on {channel}:

  Post:    {title}
  ID:      {post_id}
  Account: {account}
  Time:    {when_en} ({zone})
  Message: {error}

Please look at the account. ContentGun does not try again, so that nothing goes out twice. If the \
post is missing there, please create it again.
"""

INCOMPLETE_SUBJECT = "ContentGun: {channel}-Post unvollständig / {channel} post incomplete"
INCOMPLETE_BODY = """\
Guten Tag,

dieser Post ist auf {channel} erschienen, aber nicht alles daran hat geklappt:

  Post:      {title}
  ID:        {post_id}
  Account:   {account}
  Zeitpunkt: {when_de} ({zone})
  Adresse:   {permalink}

{missing_de}

ContentGun versucht es nicht noch einmal. Bitte sehen Sie sich den Post an und ergänzen Sie dort, \
was fehlt.

--------------------

Hello,

this post went out on {channel}, but not all of it worked out:

  Post:    {title}
  ID:      {post_id}
  Account: {account}
  Time:    {when_en} ({zone})
  Address: {permalink}

{missing_en}

ContentGun does not try again. Please look at the post and add there what is missing.
"""

REMINDER_SUBJECT = "ContentGun: {channel} bitte neu verbinden / Please connect {channel} again"
REMINDER_BODY = """\
Guten Tag,

auf diesem Account kann ContentGun nur noch bis zum {until_de} veröffentlichen:

  Kanal:   {channel}
  Account: {account}

Danach verlangt {channel} eine neue Zustimmung, und geplante Posts schlagen dort ohne sie fehl. \
Bitte öffnen Sie diesen Link und stimmen Sie mit demselben Account noch einmal zu:

  {link}

Der Link funktioniert einmal und bis zum {link_until_de}.

--------------------

Hello,

ContentGun can publish to this account only until {until_en}:

  Channel: {channel}
  Account: {account}

After that, {channel} wants the consent once more, and without it planned posts will fail there. \
Please open this link and agree again with the same account:

  {link}

The link works once and until {link_until_en}.
"""

ENDED_BODY = """\
Guten Tag,

ContentGun kann auf diesem Account nicht mehr veröffentlichen, weil {channel} die Zustimmung dafür \
nicht mehr annimmt:

  Kanal:   {channel}
  Account: {account}

Geplante Posts schlagen dort fehl, bis der Account wieder verbunden ist. Bitte öffnen Sie dafür \
diesen Link und stimmen Sie mit demselben Account noch einmal zu:

  {link}

Der Link funktioniert einmal und bis zum {link_until_de}.

Ohne neue Zustimmung löscht ContentGun am {until_de}, was es von dem Account gespeichert hat: den \
Zugang, den Namen und die Adressen seiner Videos. Die Videos selbst bleiben auf {channel}. Haben \
Sie die Zustimmung selbst beendet, müssen Sie also nichts tun.

--------------------

Hello,

ContentGun can no longer publish to this account, because {channel} does not accept the consent \
for it any more:

  Channel: {channel}
  Account: {account}

Planned posts will fail there until the account is connected again. To do that, please open this \
link and agree again with the same account:

  {link}

The link works once and until {link_until_en}.

Without a new consent, ContentGun deletes on {until_en} what it has stored about the account: the \
access, the name and the addresses of its videos. The videos themselves stay on {channel}. So if \
you ended the consent yourself, there is nothing to do.
"""

MAILS = {
    FAILED: (FAILED_SUBJECT, FAILED_BODY),
    UNKNOWN: (UNKNOWN_SUBJECT, UNKNOWN_BODY),
    PUBLISHED: (INCOMPLETE_SUBJECT, INCOMPLETE_BODY),
}
MISSING = {
    LABEL: ("  KI-Label: {error}", "  AI label: {error}"),
    COVER: ("  Titelbild: {error}", "  Cover: {error}"),
    COMMENT: (
        "  Erster Kommentar: {error}\n  Text des Kommentars: {comment}",
        "  First comment: {error}\n  Text of the comment: {comment}",
    ),
}


def failure_mail(claim: Claim, connection: Connection | Grant, sender: str) -> EmailMessage:
    """What the one who connected a tenant is told about a target that did not work out, or not in
    full, in German and in English: nobody knows here which of the two they read."""
    post, target = claim.post, claim.target
    subject, body = MAILS[target.status]
    missing = [
        [line.format(error=error, comment=post.first_comment) for line in lines]
        for part, lines in MISSING.items()
        if (error := getattr(target, f"{part}_error")) is not None
    ]
    accounts = {account.channel: account.name for account in connection.channels}
    when = local(post.publish_at)
    texts = {
        "channel": NAMES[claim.channel],
        "title": post.title,
        "post_id": post.id,
        "account": accounts.get(claim.channel, "-"),
        "when_de": when.strftime("%d.%m.%Y, %H:%M Uhr"),
        "when_en": when.strftime("%Y-%m-%d %H:%M"),
        "zone": LOCAL_ZONE.key,
        "error": target.error,
        "permalink": target.permalink or "-",
        "missing_de": "\n".join(german for german, _ in missing),
        "missing_en": "\n".join(english for _, english in missing),
    }
    return _message(subject, body, texts, sender, connection.notify)


def reminder_mail(grant: Grant, link: Link, address: str, sender: str) -> EmailMessage:
    """What the one who connected an account is told before its owner has to agree again, or once
    the consent has ended. address is that of the link."""
    body, last = REMINDER_BODY, grant.until
    if grant.ended_at is not None:
        body, last = ENDED_BODY, grant.kept_until
    until, link_until = local(last), local(link.expires_at)
    texts = {
        "channel": NAMES[grant.channel],
        "account": grant.name,
        "link": address,
        "until_de": until.strftime("%d.%m.%Y"),
        "until_en": until.strftime("%Y-%m-%d"),
        "link_until_de": link_until.strftime("%d.%m.%Y"),
        "link_until_en": link_until.strftime("%Y-%m-%d"),
    }
    return _message(REMINDER_SUBJECT, body, texts, sender, grant.notify)


def _message(
    subject: str, body: str, texts: Mapping[str, object], sender: str, to: str
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject.format(**texts)
    message["From"] = sender
    message["To"] = to
    message["Date"] = format_datetime(datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain="contentgun.invalid")
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(body.format(**texts))
    return message


class Notifier:
    """Tells who connected a tenant that a target did not work out, or not in full, and that the
    consent for an account is about to end or has ended: by mail, or with MAIL=console by a line in
    the log, which leaves out the text of the post and the link."""

    def __init__(self, config: Settings):
        self._config = config

    async def tell(self, claim: Claim, connection: Connection | Grant) -> None:
        if self._config.mail == "console":
            logger.info(
                "MAIL=console, so no mail goes out about tenant=%s channel=%s post=%s",
                claim.post.tenant,
                claim.channel,
                claim.post.id,
            )
            return
        message = failure_mail(claim, connection, self._config.mail_from)
        await asyncio.to_thread(self._send, message)

    async def remind(self, grant: Grant, link: Link) -> None:
        if self._config.mail == "console":
            logger.info(
                "MAIL=console, so no mail goes out about the consent of tenant=%s channel=%s",
                grant.tenant,
                grant.channel,
            )
            return
        address = self._config.connect_url(link.channel, link.state)
        message = reminder_mail(grant, link, address, self._config.mail_from)
        await asyncio.to_thread(self._send, message)

    def _send(self, message: EmailMessage) -> None:
        config = self._config
        port = config.smtp_port or SMTP_PORTS[config.smtp_security]
        host = config.smtp_host.strip()
        # smtplib falls back to an unverified context unless it is handed this one.
        context = ssl.create_default_context()
        if config.smtp_security == "tls":
            client = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT_S, context=context)
        else:
            client = smtplib.SMTP(host, port, timeout=TIMEOUT_S)
        with client:
            if config.smtp_security == "starttls":
                client.starttls(context=context)
            if config.smtp_user:
                client.login(config.smtp_user.strip(), config.smtp_password)
            client.send_message(message)

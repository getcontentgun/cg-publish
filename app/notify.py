import asyncio
import logging
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

from app.config import Settings
from app.store import COMMENT, COVER, FAILED, LABEL, PUBLISHED, UNKNOWN, Claim, Connection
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


def failure_mail(claim: Claim, connection: Connection, sender: str) -> EmailMessage:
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
        "channel": claim.channel.capitalize(),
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
    message = EmailMessage()
    message["Subject"] = subject.format(**texts)
    message["From"] = sender
    message["To"] = connection.notify
    message["Date"] = format_datetime(datetime.now(UTC))
    message["Message-ID"] = make_msgid(domain="contentgun.invalid")
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(body.format(**texts))
    return message


class Notifier:
    """Tells who connected a tenant that a target did not work out, or not in full: by mail, or with
    MAIL=console by a line in the log, which leaves out the text of the post."""

    def __init__(self, config: Settings):
        self._config = config

    async def tell(self, claim: Claim, connection: Connection) -> None:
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

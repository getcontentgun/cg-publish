import logging
import smtplib
import ssl
from datetime import UTC, datetime
from email.message import EmailMessage

import pytest

from app.notify import Notifier
from app.store import Claim, Grant, Link, Target
from tests.conftest import connection_of, post_of, settings_for

WINTER = int(datetime(2026, 12, 24, 17, 30, tzinfo=UTC).timestamp())
SUMMER = int(datetime(2026, 7, 1, 10, tzinfo=UTC).timestamp())
SMTP = {
    "mail": "smtp",
    "mail_from": "ContentGun <login@contentgun.example>",
    "smtp_host": "smtp.example",
}


class MailServer:
    """Takes the place of the clients of smtplib and records what is done with them."""

    def __init__(self):
        self.steps = []
        self.messages: list[EmailMessage] = []

    def client(self, kind):
        def connect(host, port, timeout, context=None):
            assert timeout == 20
            self.steps.append((kind, host, port, self._verifies(context)))
            return self

        return connect

    @staticmethod
    def _verifies(context):
        return (
            context is not None
            and context.check_hostname
            and context.verify_mode == ssl.CERT_REQUIRED
        )

    def __enter__(self):
        return self

    def __exit__(self, *error):
        self.steps.append("quit")

    def starttls(self, context):
        self.steps.append(("starttls", self._verifies(context)))

    def login(self, user, password):
        self.steps.append(("login", user, password))

    def send_message(self, message):
        self.steps.append("send")
        self.messages.append(message)


@pytest.fixture
def server(monkeypatch):
    fake = MailServer()
    monkeypatch.setattr(smtplib, "SMTP", fake.client("SMTP"))
    monkeypatch.setattr(smtplib, "SMTP_SSL", fake.client("SMTP_SSL"))
    return fake


def claim_of(channel="instagram", status="failed", error="Meta said no.", **changes):
    target = Target(channel, status=status, error=error)
    return Claim(post_of(targets=(target,), **changes), channel)


async def test_a_failure_is_told_in_german_and_in_english(tmp_path, server):
    notifier = Notifier(settings_for(tmp_path, **SMTP))
    await notifier.tell(claim_of(publish_at=WINTER), connection_of("acme"))
    (message,) = server.messages
    assert message["To"] == "team@acme.example"
    assert message["From"] == "ContentGun <login@contentgun.example>"
    assert message["Subject"] == (
        "ContentGun: Instagram-Post nicht veröffentlicht / Instagram post not published"
    )
    body = message.get_content()
    german, english = body.split("--------------------")
    for part, when in ((german, "24.12.2026, 18:30 Uhr"), (english, "2026-12-24 18:30")):
        assert f"{when} (Europe/Berlin)" in part
        for detail in ("First line of the caption", "po_1", "acme", "Instagram", "Meta said no."):
            assert detail in part
    assert "nicht auf Instagram erschienen" in german
    assert "did not go out on Instagram" in english
    assert "And the rest" not in body


async def test_an_unknown_outcome_asks_to_look_at_the_account(tmp_path, server):
    notifier = Notifier(settings_for(tmp_path, **SMTP))
    claim = claim_of("facebook", "unknown", publish_at=SUMMER)
    await notifier.tell(claim, connection_of("acme"))
    (message,) = server.messages
    assert message["Subject"] == (
        "ContentGun: Bitte Facebook-Post prüfen / Please check your Facebook post"
    )
    body = message.get_content()
    assert "01.07.2026, 12:00 Uhr (Europe/Berlin)" in body
    assert "Acme GmbH" in body
    assert "Bitte sehen Sie auf dem Account nach." in body
    assert "Please look at the account." in body


async def test_a_post_that_is_out_in_part_tells_what_to_add(tmp_path, server):
    target = Target(
        "facebook",
        status="published",
        permalink="https://www.facebook.com/1",
        label_error="Meta said no.",
        cover_error="The file could not be fetched from the storage.",
        comment_error="Meta did not answer in time.",
    )
    post = post_of(targets=(target,), first_comment="Read more", publish_at=WINTER)
    notifier = Notifier(settings_for(tmp_path, **SMTP))
    await notifier.tell(Claim(post, "facebook"), connection_of("acme"))
    (message,) = server.messages
    assert message["Subject"] == (
        "ContentGun: Facebook-Post unvollständig / Facebook post incomplete"
    )
    german, english = message.get_content().split("--------------------")
    assert "24.12.2026, 18:30 Uhr (Europe/Berlin)" in german
    for line in (
        "  Adresse:   https://www.facebook.com/1",
        "  KI-Label: Meta said no.",
        "  Titelbild: The file could not be fetched from the storage.",
        "  Erster Kommentar: Meta did not answer in time.",
        "  Text des Kommentars: Read more",
    ):
        assert line in german.splitlines()
    for line in (
        "  Address: https://www.facebook.com/1",
        "  AI label: Meta said no.",
        "  Cover: The file could not be fetched from the storage.",
        "  First comment: Meta did not answer in time.",
        "  Text of the comment: Read more",
    ):
        assert line in english.splitlines()


async def test_a_post_that_is_out_in_part_leaves_out_what_worked(tmp_path, server):
    target = Target("facebook", status="published", label_status="failed", label_error="No.")
    post = post_of(targets=(target,), first_comment="Read more")
    notifier = Notifier(settings_for(tmp_path, **SMTP))
    await notifier.tell(Claim(post, "facebook"), connection_of("acme"))
    body = server.messages[0].get_content()
    assert "KI-Label: No." in body and "Kommentar" not in body


@pytest.mark.parametrize(
    ("changes", "steps"),
    [
        (
            {"smtp_user": "mailer", "smtp_password": "secret"},
            [
                ("SMTP", "smtp.example", 587, False),
                ("starttls", True),
                ("login", "mailer", "secret"),
                "send",
                "quit",
            ],
        ),
        ({"smtp_security": "TLS"}, [("SMTP_SSL", "smtp.example", 465, True), "send", "quit"]),
        (
            {"smtp_port": "2525"},
            [("SMTP", "smtp.example", 2525, False), ("starttls", True), "send", "quit"],
        ),
    ],
)
async def test_mail_goes_out_encrypted_only(tmp_path, server, changes, steps):
    notifier = Notifier(settings_for(tmp_path, **(SMTP | changes)))
    await notifier.tell(claim_of(), connection_of("acme"))
    assert server.steps == steps


GRANT = Grant("acme", "linkedin", "1", "Ada Acme", "team@acme.example", 1, WINTER)
LINK = Link("acme", "linkedin", "the-state", "team@acme.example", SUMMER)


async def test_a_reminder_brings_the_link_to_agree_again(tmp_path, server):
    config = settings_for(tmp_path, public_api_url="https://api.example", **SMTP)
    await Notifier(config).remind(GRANT, LINK)
    (message,) = server.messages
    assert message["To"] == "team@acme.example"
    assert message["Subject"] == (
        "ContentGun: LinkedIn bitte neu verbinden / Please connect LinkedIn again"
    )
    german, english = message.get_content().split("--------------------")
    for part, until, link_until in (
        (german, "bis zum 24.12.2026", "bis zum 01.07.2026"),
        (english, "until 2026-12-24", "until 2026-07-01"),
    ):
        assert until in part and link_until in part
        assert "Ada Acme" in part
        assert "  https://api.example/connect/linkedin/the-state" in part.splitlines()


async def test_an_ended_consent_says_what_is_deleted_and_when(tmp_path, server):
    grant = Grant("acme", "youtube", "1", "Acme Films", "team@acme.example", 1, None, WINTER)
    link = Link("acme", "youtube", "the-state", "team@acme.example", SUMMER)
    config = settings_for(tmp_path, public_api_url="https://api.example", **SMTP)
    await Notifier(config).remind(grant, link)
    (message,) = server.messages
    assert message["Subject"] == (
        "ContentGun: YouTube bitte neu verbinden / Please connect YouTube again"
    )
    german, english = message.get_content().split("--------------------")
    for part, details in (
        (
            german,
            ("nicht mehr veröffentlichen", "bis zum 01.07.2026", "löscht ContentGun am 31.12.2026"),
        ),
        (
            english,
            ("can no longer publish", "until 2026-07-01", "ContentGun deletes on 2026-12-31"),
        ),
    ):
        for detail in (*details, "Acme Films", "YouTube"):
            assert detail in part
        assert "  https://api.example/connect/youtube/the-state" in part.splitlines()


async def test_mail_console_writes_a_line_without_the_text(tmp_path, server, caplog):
    caplog.set_level(logging.INFO)
    notifier = Notifier(settings_for(tmp_path))
    await notifier.tell(claim_of(), connection_of("acme"))
    await notifier.remind(GRANT, LINK)
    assert server.steps == []
    assert [record.getMessage() for record in caplog.records] == [
        "MAIL=console, so no mail goes out about tenant=acme channel=instagram post=po_1",
        "MAIL=console, so no mail goes out about the consent of tenant=acme channel=linkedin",
    ]

from datetime import UTC, datetime

import pytest

from app.feed import calendar
from app.store import Target
from tests.conftest import (
    KEPT,
    NOW,
    connect,
    connection_of,
    post_of,
    running,
    store_post,
    stored,
    write_tenants_file,
)

DAY = 24 * 60 * 60
CANCELLED = {"status": "cancelled"}


def moment(seconds):
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y%m%dT%H%M%SZ")


def path_of(config, tenant="acme", *, rotate=False):
    with stored(config) as store:
        return f"/c/{store.feed_token(tenant, rotate=rotate)}.ics"


def content_lines(text):
    """The lines of a calendar as they were before they were folded."""
    assert text.endswith("\r\n")
    return text.replace("\r\n ", "").split("\r\n")[:-1]


def values_of(text, name):
    return [
        line.partition(":")[2] for line in content_lines(text) if line.partition(":")[0] == name
    ]


async def test_the_calendar_holds_an_event_for_every_post(config, clock):
    connect(config, "acme")
    address = "https://www.instagram.com/p/1/"
    store_post(
        config,
        post_of(),
        instagram={"status": "published", "permalink": address},
        facebook={"status": "unknown", "error": "Meta did not answer in time."},
    )
    path = path_of(config)
    async with running(config, clock) as client:
        response = await client.get(path)
        head = await client.head(path)
    assert (response.status_code, head.status_code) == (200, 200)
    assert response.headers["content-type"] == "text/calendar; charset=utf-8"
    assert response.headers["access-control-allow-origin"] == "*"
    assert head.headers["content-length"] == response.headers["content-length"]
    description = "\\n".join(
        [
            "First line of the caption\\n\\nAnd the rest\\n",
            f"Instagram: published\\, {address}",
            "Facebook: unknown\\, Meta did not answer in time.\\n",
            KEPT,
        ]
    )
    assert content_lines(response.text) == [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ContentGun//contentgun-publish//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:ContentGun: Acme GmbH",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
        "BEGIN:VEVENT",
        "UID:po_1",
        f"DTSTAMP:{moment(NOW - 3600)}",
        f"LAST-MODIFIED:{moment(NOW - 3600)}",
        f"DTSTART:{moment(NOW)}",
        f"DTEND:{moment(NOW + 15 * 60)}",
        "SUMMARY:First line of the caption (Instagram\\, Facebook unknown)",
        f"DESCRIPTION:{description}",
        "TRANSP:TRANSPARENT",
        "END:VEVENT",
        "END:VCALENDAR",
    ]


def test_an_event_shows_the_first_comment(config):
    post = post_of(first_comment="Read more, see below")
    (description,) = values_of(calendar("ContentGun", [post]), "DESCRIPTION")
    parts = description.split("\\n\\n")
    assert parts[1:3] == ["And the rest", "First comment: Read more\\, see below"]


async def test_what_was_cancelled_and_what_is_long_past_is_left_out(config, clock):
    connect(config, "acme")
    with stored(config) as store:
        store.connect(connection_of("studio"), "token")
    for post_id, publish_at in (
        ("po_oldest", NOW - 90 * DAY),
        ("po_too_old", NOW - 90 * DAY - 1),
        ("po_planned", NOW + 180 * DAY),
        ("po_cancelled", NOW + DAY),
    ):
        store_post(config, post_of(post_id, publish_at=publish_at))
    store_post(config, post_of("po_of_studio", tenant="studio", publish_at=NOW + DAY))
    with stored(config) as store:
        for claim in store.claim_due(NOW):
            store.update_target(claim, NOW, status="published")
    path, other = path_of(config), path_of(config, "studio")
    async with running(config, clock) as client:
        await client.delete("/v1/posts/po_cancelled", headers={"Authorization": "Bearer acme-key"})
        assert values_of((await client.get(path)).text, "UID") == ["po_oldest", "po_planned"]
        assert values_of((await client.get(other)).text, "UID") == ["po_of_studio"]


async def test_only_the_current_url_of_a_tenant_opens_the_calendar(config, clock):
    replaced = path_of(config)
    current = path_of(config, rotate=True)
    async with running(config, clock) as client:
        # Without a connection it is empty, not missing.
        assert values_of((await client.get(current)).text, "X-WR-CALNAME") == ["ContentGun"]
        for path in (replaced, "/c/unknown.ics", "/c/.ics", current.removesuffix(".ics")):
            response = await client.get(path)
            assert response.status_code == 404
            assert response.json() == {"ok": False, "error": "Not found."}
        write_tenants_file(config.tenants_file, {"acme": {"api_keys": [], "publish": False}})
        assert (await client.get(current)).status_code == 404


@pytest.mark.parametrize(
    ("text", "summary"),
    [
        ("One, two; three \\ four: five", "One\\, two\\; three \\\\ four: five (Facebook)"),
        ("Bell\x07 and return\r\nNext", "Bell and return (Facebook)"),
        ("x" * 81, f"{'x' * 79}… (Facebook)"),
        ("x" * 80, f"{'x' * 80} (Facebook)"),
    ],
)
def test_a_title_is_escaped_and_shortened(text, summary):
    post = post_of(text=text, targets=(Target("facebook"),))
    assert values_of(calendar("ContentGun", [post]), "SUMMARY") == [summary]


def test_long_lines_are_folded_between_characters():
    text = "Grüße aus München \N{ROCKET} " * 40
    folded = calendar("ContentGun", [post_of(text=text)])
    lines = folded.encode("utf-8").split(b"\r\n")
    assert max(len(line) for line in lines) == 75
    # A character cut in two would not decode.
    assert "".join(line.decode("utf-8") for line in lines)
    (description,) = values_of(folded, "DESCRIPTION")
    assert description.startswith(text)

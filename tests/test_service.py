import json
import logging

import pytest
from pydantic import ValidationError

from app import __version__
from app.config import ROOT_DIR, Settings
from app.logs import JsonFormatter
from app.main import create_app
from tests.conftest import (
    API_KEY,
    APPS,
    INTERNAL_KEY,
    bearer,
    connect,
    running,
    settings_for,
)
from tests.fake_graph import INSTAGRAM_ID, PAGE_ID, TOKEN

SMTP = {
    "mail": "smtp",
    "mail_from": "ContentGun <login@contentgun.example>",
    "smtp_host": "smtp.example",
    "smtp_user": "user",
    "smtp_password": "password",
}
CHANNELS = [
    {"channel": "instagram", "id": INSTAGRAM_ID, "name": "acme"},
    {"channel": "facebook", "id": PAGE_ID, "name": "Acme GmbH"},
]


async def test_health_needs_no_key_and_names_the_version(config):
    async with running(config) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "service": "contentgun-publish",
        "version": __version__,
    }


async def test_the_channels_of_a_tenant_come_without_the_token(config, caplog):
    caplog.set_level(logging.DEBUG)
    connect(config, "acme")
    async with running(config) as client:
        response = await client.get("/v1/channels", headers=bearer("acme-key"))
        assert response.json() == {"ok": True, "channels": CHANNELS}
        internal = await client.get("/v1/channels", headers=bearer(INTERNAL_KEY, "acme"))
        assert internal.json() == response.json()
    assert "1 tenants connected" in caplog.text
    assert TOKEN not in response.text + caplog.text


async def test_a_tenant_sees_its_own_channels_only(config):
    connect(config, "acme")
    async with running(config) as client:
        response = await client.get("/v1/channels", headers=bearer("studio-key"))
    assert response.json() == {"ok": True, "channels": []}


async def test_a_connection_made_while_the_service_runs_shows_at_once(config):
    async with running(config) as client:
        connect(config, "acme", instagram_id=None)
        response = await client.get("/v1/channels", headers=bearer("acme-key"))
    assert response.json()["channels"] == CHANNELS[1:]


@pytest.mark.parametrize(
    ("headers", "status", "message"),
    [
        ({}, 401, "Unauthorized."),
        (bearer("wrong-key"), 401, "Unauthorized."),
        (bearer("quiet-key"), 403, "Publishing is not enabled for this tenant."),
        (bearer(INTERNAL_KEY, "quiet"), 403, "Publishing is not enabled for this tenant."),
        (bearer(INTERNAL_KEY), 400, "The internal key needs the header X-Contentgun-Tenant."),
        (bearer(INTERNAL_KEY, "nobody"), 400, "The header X-Contentgun-Tenant names no known"),
    ],
)
async def test_who_may_not_publish_gets_a_sentence(config, headers, status, message):
    async with running(config) as client:
        response = await client.get("/v1/channels", headers=headers)
    assert response.status_code == status
    body = response.json()
    assert body["ok"] is False and body["error"].startswith(message)
    assert ("WWW-Authenticate" in response.headers) is (status == 401)


async def test_an_unknown_route_answers_with_the_envelope(config):
    async with running(config) as client:
        response = await client.get("/openapi.json")
    assert (response.status_code, response.json()) == (404, {"ok": False, "error": "Not found."})
    assert response.headers["X-Request-Id"]


async def test_the_one_tenant_of_api_keys_may_publish(tmp_path):
    async with running(settings_for(tmp_path)) as client:
        response = await client.get("/v1/channels", headers=bearer(API_KEY))
    assert response.json() == {"ok": True, "channels": []}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"token_key": ""}, "TOKEN_KEY must be set"),
        ({"token_key": "short"}, "at least 32 characters"),
        ({"token_key": INTERNAL_KEY, "internal_key": INTERNAL_KEY}, "must not be INTERNAL_KEY"),
        ({"public_files_url": ""}, "PUBLIC_FILES_URL must be"),
        ({"public_files_url": "files.example"}, "PUBLIC_FILES_URL must be"),
        ({"public_files_url": "https://files.example/?a=b"}, "PUBLIC_FILES_URL must be"),
        ({"api_keys": ""}, "Set TENANTS_FILE or API_KEYS"),
        ({"assets_base_url": ""}, "ASSETS_BASE_URL must be"),
        ({"assets_base_url": "assets:8010"}, "ASSETS_BASE_URL must be"),
        ({"assets_keep_key": " "}, "ASSETS_KEEP_KEY must be set"),
        ({"mail": "smtp"}, "SMTP_HOST must be set"),
        ({"mail": "", "smtp_host": ""}, "SMTP_HOST must be set"),
        ({"smtp_host": "smtp.example"}, "MAIL=console sends no mail, but SMTP_HOST is set"),
        (SMTP | {"smtp_password": ""}, "SMTP_USER and SMTP_PASSWORD go together"),
        (SMTP | {"mail_from": ""}, "MAIL_FROM must be a sender address"),
        (SMTP | {"mail_from": "a@b.example\nBcc: c@d.example"}, "MAIL_FROM must be a sender"),
        (APPS | {"tiktok_client_secret": " "}, "TIKTOK_CLIENT_ID and TIKTOK_CLIENT_SECRET go toge"),
        (APPS | {"youtube_client_id": ""}, "YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET go toget"),
        (APPS | {"linkedin_client_id": ""}, "LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET go to"),
        (APPS | {"public_api_url": ""}, "PUBLIC_API_URL must be"),
        (APPS | {"public_api_url": "http://api.example"}, "PUBLIC_API_URL must start with https"),
    ],
)
def test_a_missing_or_wrong_setting_stops_the_start(tmp_path, changes, message):
    with pytest.raises(RuntimeError, match=message):
        create_app(settings_for(tmp_path, **changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"graph_api_version": "27.0"},
        {"graph_api_version": "v27"},
        {"graph_api_version": "v27.0/me"},
        {"linkedin_api_version": "2026-11"},
        {"late_tolerance_minutes": "0"},
        {"max_schedule_days": "-1"},
        {"max_schedule_days": "193"},
        {"mail": "sendmail"},
        {"smtp_port": "70000"},
        {"smtp_security": "none"},
    ],
)
def test_a_value_that_makes_no_sense_is_refused(tmp_path, changes):
    with pytest.raises(ValidationError):
        settings_for(tmp_path, **changes)


def test_a_blank_setting_is_one_that_is_not_set(tmp_path):
    names = ("graph_api_version", "late_tolerance_minutes", "smtp_port", "log_format", "data_dir")
    config = Settings(**dict.fromkeys(names, " "))
    assert (config.graph_api_version, config.late_tolerance_minutes) == ("v27.0", 60)
    assert (config.smtp_port, config.log_format) == (None, "text")
    assert config.data_dir == ROOT_DIR / "data"


async def test_a_second_service_on_the_same_database_does_not_start(config):
    async with running(config):
        with pytest.raises(RuntimeError, match="Another service uses this database"):
            async with running(config):
                pass
    async with running(config) as client:
        assert (await client.get("/health")).status_code == 200


async def test_a_token_key_that_opens_no_token_stops_the_start(config):
    connect(config, "acme")
    changed = config.model_copy(update={"token_key": "another-key-of-at-least-32-characters"})
    with pytest.raises(RuntimeError, match="'acme' does not open"):
        async with running(changed):
            pass


def test_a_json_log_line_has_the_fields_of_the_other_services():
    record = logging.LogRecord("app.x", logging.INFO, __file__, 1, "Hello %s", ("you",), None)
    line = json.loads(JsonFormatter().format(record))
    assert set(line) == {"time", "level", "logger", "msg", "request_id"}
    assert (line["msg"], line["request_id"]) == ("Hello you", None)

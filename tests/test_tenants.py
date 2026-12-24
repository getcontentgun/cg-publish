import os

import pytest

from app.tenants import Internal, Tenants
from tests.conftest import INTERNAL_KEY, key_hash, write_tenants_file


def from_file(path, internal_key=""):
    return Tenants(tenants_file=path, api_keys=(), internal_key=internal_key)


def test_api_keys_make_the_one_tenant_default_with_publishing_on():
    tenants = Tenants(tenants_file=None, api_keys=("a-key",), internal_key="")
    tenant = tenants.authenticate("a-key")
    assert (tenant.name, tenant.publish) == ("default", True)
    assert tenants.authenticate("another-key") is None


def test_the_file_gives_each_tenant_its_keys_and_its_switch(tmp_path):
    path = write_tenants_file(
        tmp_path / "tenants.toml",
        {
            "acme": {"api_keys": [key_hash("acme-key")], "publish": True},
            "studio": {"api_keys": [key_hash("studio-key")]},
        },
    )
    tenants = from_file(path)
    assert tenants.authenticate("acme-key").publish is True
    assert tenants.authenticate("studio-key").publish is False
    assert tenants.enabled == ["acme"]


def test_the_keys_contentgun_assets_checks_are_ignored(tmp_path):
    path = write_tenants_file(
        tmp_path / "tenants.toml",
        {
            "acme": {
                "api_keys": [key_hash("acme-key")],
                "emails": ["team@acme.example"],
                "domains": ["acme.example"],
                "bundles": ["acme-cards"],
                "default_template": "acme-cards/card",
                "transcribe": True,
                "publish": True,
            }
        },
    )
    assert from_file(path).find("acme").publish is True


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ({"api_keys": ["plain-key"]}, "no hash"),
        ({"api_keys": "sha256:x"}, "as strings"),
        ({"publish": "yes"}, "true or false"),
        ({"publish": 1}, "true or false"),
    ],
)
def test_a_malformed_value_stops_the_start(tmp_path, table, message):
    path = write_tenants_file(tmp_path / "tenants.toml", {"acme": table})
    with pytest.raises(RuntimeError, match=message):
        from_file(path)


def test_a_key_of_two_tenants_stops_the_start(tmp_path):
    shared = key_hash("shared")
    path = write_tenants_file(
        tmp_path / "tenants.toml",
        {"acme": {"api_keys": [shared]}, "studio": {"api_keys": [shared]}},
    )
    with pytest.raises(RuntimeError, match="shares an API key"):
        from_file(path)


def test_keys_and_file_together_stop_the_start(tmp_path):
    path = write_tenants_file(tmp_path / "tenants.toml", {"acme": {}})
    with pytest.raises(RuntimeError, match="both set"):
        Tenants(tenants_file=path, api_keys=("a-key",), internal_key="")


def test_without_keys_and_file_the_start_stops():
    with pytest.raises(RuntimeError, match="Set TENANTS_FILE or API_KEYS"):
        Tenants(tenants_file=None, api_keys=(), internal_key="")


def test_the_internal_key_authenticates_as_internal():
    tenants = Tenants(tenants_file=None, api_keys=("a-key",), internal_key=INTERNAL_KEY)
    assert tenants.authenticate(INTERNAL_KEY) is Internal.ACCESS


@pytest.mark.parametrize(
    ("internal_key", "message"), [("short", "at least 32"), ("a" * 40, "also an API key")]
)
def test_a_weak_or_shared_internal_key_stops_the_start(internal_key, message):
    with pytest.raises(RuntimeError, match=message):
        Tenants(tenants_file=None, api_keys=("a" * 40,), internal_key=internal_key)


def _touch_later(path):
    stamp = path.stat().st_mtime_ns + 2_000_000_000
    os.utime(path, ns=(stamp, stamp))


def test_a_changed_file_is_read_again(tmp_path):
    path = write_tenants_file(tmp_path / "tenants.toml", {"acme": {"api_keys": [key_hash("k")]}})
    tenants = from_file(path)
    assert tenants.authenticate("k").publish is False
    write_tenants_file(path, {"acme": {"api_keys": [key_hash("k")], "publish": True}})
    _touch_later(path)
    assert tenants.authenticate("k").publish is True


def test_an_invalid_change_keeps_the_tenants_read_before(tmp_path, caplog):
    path = write_tenants_file(
        tmp_path / "tenants.toml", {"acme": {"api_keys": [key_hash("k")], "publish": True}}
    )
    tenants = from_file(path)
    path.write_text("[tenants.acme\n", encoding="utf-8")
    _touch_later(path)
    assert tenants.authenticate("k").publish is True
    assert "not taken" in caplog.text

import hashlib
import hmac
import logging
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from app.config import Settings

logger = logging.getLogger(__name__)

SHORT_FORM_TENANT = "default"
NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
KEY_HASH = re.compile(r"sha256:([0-9a-fA-F]{64})")
MIN_INTERNAL_KEY_LENGTH = 32


class Internal(Enum):
    """What the internal key authenticates as: a service that names the tenant per request."""

    ACCESS = "internal"


@dataclass(frozen=True)
class Tenant:
    name: str
    publish: bool


@dataclass(frozen=True)
class Directory:
    tenants: dict[str, Tenant]
    credentials: tuple[tuple[Tenant | Internal, bytes], ...]


def key_digest(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def _strings(path: Path, name: str, value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RuntimeError(f"{path}: Tenant {name!r} must list its api_keys as strings.")
    return value


def read_tenants_file(path: Path) -> dict[str, tuple[Tenant, tuple[bytes, ...]]]:
    """Every tenant of the file with the hashes of its keys. Only api_keys and publish are read;
    contentgun-assets checks every other key."""
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        raise RuntimeError(f"{path}: TENANTS_FILE names a file that does not exist.") from None
    except OSError as exc:
        raise RuntimeError(f"{path}: The tenants file cannot be read: {exc.strerror}.") from None
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"{path}: The tenants file is not valid TOML: {exc}.") from None

    table = raw.get("tenants")
    if not isinstance(table, dict) or not table:
        raise RuntimeError(f"{path}: The tenants file declares no tenant.")
    owners: dict[bytes, str] = {}
    entries = {}
    for name in sorted(table):
        entry = table[name]
        if not NAME.fullmatch(name):
            raise RuntimeError(
                f"{path}: The tenant name {name!r} must use lowercase letters, digits and hyphens."
            )
        if not isinstance(entry, dict):
            raise RuntimeError(f"{path}: Tenant {name!r} must be a table.")
        hashes = []
        for value in _strings(path, name, entry.get("api_keys", [])):
            match = KEY_HASH.fullmatch(value.strip())
            if match is None:
                # The value is left out of the message: it may be a key pasted in by mistake.
                raise RuntimeError(
                    f"{path}: Tenant {name!r} has an entry in api_keys that is no hash of the "
                    "form 'sha256:<64 hex digits>'."
                )
            digest = bytes.fromhex(match.group(1))
            owner = owners.get(digest)
            if owner is not None and owner != name:
                raise RuntimeError(f"{path}: Tenant {name!r} shares an API key with {owner!r}.")
            owners[digest] = name
            hashes.append(digest)
        publish = entry.get("publish", False)
        if not isinstance(publish, bool):
            raise RuntimeError(f"{path}: Tenant {name!r} must set publish to true or false.")
        entries[name] = (Tenant(name, publish), tuple(dict.fromkeys(hashes)))
    return entries


def build_directory(
    entries: dict[str, tuple[Tenant, tuple[bytes, ...]]], internal_key: str
) -> Directory:
    credentials: list[tuple[Tenant | Internal, bytes]] = [
        (tenant, digest) for tenant, digests in entries.values() for digest in digests
    ]
    internal_key = internal_key.strip()
    if internal_key:
        if len(internal_key) < MIN_INTERNAL_KEY_LENGTH:
            raise RuntimeError(
                f"INTERNAL_KEY must be at least {MIN_INTERNAL_KEY_LENGTH} characters long."
            )
        digest = key_digest(internal_key)
        if any(stored == digest for _, stored in credentials):
            raise RuntimeError("INTERNAL_KEY is also an API key of a tenant.")
        credentials.append((Internal.ACCESS, digest))
    return Directory({name: tenant for name, (tenant, _) in entries.items()}, tuple(credentials))


def _stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size, status.st_ino


class Tenants:
    """The tenants and their keys, from the tenants file that contentgun-assets reads, or with
    API_KEYS the one tenant 'default'. The file is read again when it changes; a changed file that
    is invalid or gone leaves what was read before in use."""

    def __init__(
        self,
        *,
        tenants_file: Path | None,
        api_keys: Sequence[str],
        internal_key: str,
    ):
        if tenants_file is not None and api_keys:
            raise RuntimeError("API_KEYS and TENANTS_FILE are both set. Set one of them.")
        if tenants_file is None and not api_keys:
            raise RuntimeError("Set TENANTS_FILE or API_KEYS, or no request can authenticate.")
        self._path = tenants_file
        self._internal_key = internal_key
        if tenants_file is None:
            digests = tuple(dict.fromkeys(key_digest(key) for key in api_keys))
            entries = {SHORT_FORM_TENANT: (Tenant(SHORT_FORM_TENANT, True), digests)}
            self._stamp = None
        else:
            self._stamp = _stamp(tenants_file)
            entries = read_tenants_file(tenants_file)
        self._directory = build_directory(entries, internal_key)
        self._report()

    @property
    def names(self) -> list[str]:
        self._refresh()
        return sorted(self._directory.tenants)

    @property
    def enabled(self) -> list[str]:
        self._refresh()
        return sorted(name for name, tenant in self._directory.tenants.items() if tenant.publish)

    @property
    def internal_key(self) -> bool:
        return bool(self._internal_key.strip())

    def find(self, name: str) -> Tenant | None:
        self._refresh()
        return self._directory.tenants.get(name)

    def authenticate(self, key: str) -> Tenant | Internal | None:
        self._refresh()
        digest = key_digest(key)
        found: Tenant | Internal | None = None
        # No break on a match: the time taken must not tell which stored key matched.
        for owner, stored in self._directory.credentials:
            if hmac.compare_digest(digest, stored):
                found = owner
        return found

    def _refresh(self) -> None:
        if self._path is None:
            return
        stamp = _stamp(self._path)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        if stamp is None:
            logger.warning("%s is gone; the tenants read before stay in use.", self._path)
            return
        try:
            directory = build_directory(read_tenants_file(self._path), self._internal_key)
        except RuntimeError as exc:
            logger.warning("The tenants file changed and is invalid, so it was not taken: %s", exc)
            return
        self._directory = directory
        self._report()

    def _report(self) -> None:
        tenants = self._directory.tenants
        enabled = [name for name, tenant in sorted(tenants.items()) if tenant.publish]
        logger.info(
            "Read %d tenants, publishing is on for %s.",
            len(tenants),
            ", ".join(enabled) or "none",
        )


def open_tenants(config: Settings) -> Tenants:
    return Tenants(
        tenants_file=config.tenants_file,
        api_keys=config.api_key_list,
        internal_key=config.internal_key,
    )

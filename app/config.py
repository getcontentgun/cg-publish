from email.utils import parseaddr
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[1]
MIN_TOKEN_KEY_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    api_keys: str = ""
    tenants_file: Path | None = None
    internal_key: str = ""
    token_key: str = ""
    public_files_url: str = ""
    assets_base_url: str = ""
    assets_keep_key: str = ""
    data_dir: Path = ROOT_DIR / "data"
    graph_api_version: str = Field(default="v27.0", pattern=r"^v[0-9]+\.[0-9]+$")
    public_api_url: str = ""
    tiktok_client_id: str = ""
    tiktok_client_secret: str = ""
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    linkedin_api_version: str = Field(default="202611", pattern=r"^[0-9]{6}$")
    late_tolerance_minutes: int = Field(default=60, ge=1)
    # contentgun-assets keeps a file 199 days at most, and Posts asks for 7 days after the post.
    max_schedule_days: int = Field(default=180, ge=1, le=192)
    mail: Literal["smtp", "console"] = "smtp"
    mail_from: str = ""
    smtp_host: str = ""
    smtp_port: int | None = Field(default=None, gt=0, lt=65536)
    smtp_security: Literal["starttls", "tls"] = "starttls"
    smtp_user: str = ""
    smtp_password: str = ""
    log_format: Literal["text", "json"] = "text"

    @field_validator("*", mode="before")
    @classmethod
    def blank_means_default(cls, value: object, info: ValidationInfo) -> object:
        # Compose and the test suite blank a variable this way; env_ignore_empty would fall back to
        # the line in .env instead.
        if isinstance(value, str) and not value.strip():
            return cls.model_fields[info.field_name].default
        return value

    @field_validator("mail", "smtp_security", "log_format", mode="before")
    @classmethod
    def ignore_case(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("public_files_url", "assets_base_url", "public_api_url")
    @classmethod
    def without_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("tenants_file", "data_dir")
    @classmethod
    def anchor_path(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        value = value.expanduser()
        return value if value.is_absolute() else ROOT_DIR / value

    @property
    def api_key_list(self) -> list[str]:
        return [key.strip() for key in self.api_keys.split(",") if key.strip()]

    @property
    def apps(self) -> dict[str, tuple[str, str]]:
        """The id and the secret of ContentGun's app at every platform that has one here."""
        apps = {
            "tiktok": (self.tiktok_client_id, self.tiktok_client_secret),
            "youtube": (self.youtube_client_id, self.youtube_client_secret),
            "linkedin": (self.linkedin_client_id, self.linkedin_client_secret),
        }
        return {
            channel: (client_id.strip(), secret.strip())
            for channel, (client_id, secret) in apps.items()
            if client_id or secret
        }

    def connect_url(self, channel: str, state: str = "") -> str:
        """The link with this secret. Without one it is where the platform sends the owner of an
        account back to, and its app has to name the same address. TikTok takes it only with the
        slash at its end."""
        return f"{self.public_api_url}/connect/{channel}/{state}"


def _check_address(name: str, value: str, example: str) -> None:
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise RuntimeError(f"{name} must be an http:// or https:// address such as {example}.")


def _check_mail(config: Settings) -> None:
    if config.mail == "console":
        if config.smtp_host.strip():
            raise RuntimeError(
                "MAIL=console sends no mail, but SMTP_HOST is set. Leave SMTP_HOST empty or set "
                "MAIL=smtp."
            )
        return
    if not config.smtp_host.strip():
        raise RuntimeError(
            "SMTP_HOST must be set: who connected a tenant is told by mail when a post fails. "
            "For development, MAIL=console writes a line to the log instead."
        )
    if bool(config.smtp_user) != bool(config.smtp_password):
        raise RuntimeError("SMTP_USER and SMTP_PASSWORD go together: set both or neither.")
    if "@" not in parseaddr(config.mail_from)[1] or not config.mail_from.isprintable():
        raise RuntimeError(
            "MAIL_FROM must be a sender address, such as 'ContentGun <login@contentgun.de>'."
        )


def _check_apps(config: Settings) -> None:
    for channel, app in config.apps.items():
        if not all(app):
            name = channel.upper()
            raise RuntimeError(
                f"{name}_CLIENT_ID and {name}_CLIENT_SECRET go together: set both or neither."
            )
    if config.apps:
        _check_address("PUBLIC_API_URL", config.public_api_url, "https://api.contentgun.de")
        if not config.public_api_url.startswith("https://"):
            raise RuntimeError("PUBLIC_API_URL must start with https://, or no platform takes it.")


def check(config: Settings) -> None:
    """What the service and its admin commands cannot work without."""
    token_key = config.token_key.strip()
    if len(token_key) < MIN_TOKEN_KEY_LENGTH:
        raise RuntimeError(
            f"TOKEN_KEY must be set, to at least {MIN_TOKEN_KEY_LENGTH} characters: "
            "openssl rand -hex 32."
        )
    if token_key == config.internal_key.strip():
        raise RuntimeError("TOKEN_KEY must not be INTERNAL_KEY. Give it a value of its own.")
    _check_address("PUBLIC_FILES_URL", config.public_files_url, "https://files.contentgun.de")
    _check_address("ASSETS_BASE_URL", config.assets_base_url, "http://assets:8010")
    if not config.assets_keep_key.strip():
        raise RuntimeError("ASSETS_KEEP_KEY must be set, to the KEEP_KEY of contentgun-assets.")
    _check_apps(config)
    _check_mail(config)


settings = Settings()

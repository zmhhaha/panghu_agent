"""Explicit local and OIDC deployment configuration."""
from dataclasses import dataclass
import os
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_url: str
    data_root: Path
    auth_mode: str
    local_token: str
    csrf_secret: str
    allowed_origins: tuple[str, ...]
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    web_root: Path | None = None
    schedule_input: Path | None = None
    schedule_calendar: Path | None = None
    schedule_owner: str = ""

    def __post_init__(self):
        if self.auth_mode not in {"local", "oidc"}:
            raise ValueError("STOCK_AUTH_MODE must be local or oidc")
        if len(self.csrf_secret) < 32:
            raise ValueError("STOCK_CSRF_SECRET must contain at least 32 characters")
        if not self.allowed_origins:
            raise ValueError("At least one exact allowed origin is required")
        for origin in self.allowed_origins:
            parsed = urlsplit(origin)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username:
                raise ValueError("Allowed origins must be exact HTTP(S) origins")
            if self.auth_mode == "local" and parsed.hostname not in {"localhost", "127.0.0.1", "::1", "testserver"}:
                raise ValueError("Local authentication only permits loopback origins")
        if self.auth_mode == "local" and (len(self.local_token) < 32 or any(ord(x) < 33 for x in self.local_token)):
            raise ValueError("STOCK_LOCAL_TOKEN must be an explicit token of at least 32 characters")
        if self.auth_mode == "oidc":
            if not self.database_url.startswith("postgresql"):
                raise ValueError("OIDC deployments require PostgreSQL")
            if not self.oidc_issuer or not self.oidc_audience or urlsplit(self.oidc_jwks_url).scheme != "https":
                raise ValueError("OIDC issuer, audience and HTTPS JWKS URL are required")
            if any(urlsplit(o).scheme != "https" for o in self.allowed_origins):
                raise ValueError("OIDC deployments require HTTPS origins")
        if self.schedule_input or self.schedule_calendar or self.schedule_owner:
            if not self.schedule_input or not self.schedule_calendar or len(self.schedule_owner)!=64 or any(c not in "0123456789abcdef" for c in self.schedule_owner):
                raise ValueError("Scheduled operation requires input, exchange calendar and an explicit owner hash")

    @classmethod
    def from_env(cls):
        root = Path(os.environ.get("STOCK_DATA_ROOT", ".stock-workbench")).resolve()
        return cls(database_url=os.environ.get("STOCK_DATABASE_URL", "sqlite:///" + str(root / "business.db")),
                   data_root=root, auth_mode=os.environ.get("STOCK_AUTH_MODE", "local"),
                   local_token=os.environ.get("STOCK_LOCAL_TOKEN", ""),
                   csrf_secret=os.environ.get("STOCK_CSRF_SECRET", ""),
                   allowed_origins=tuple(x.strip() for x in os.environ.get("STOCK_ALLOWED_ORIGINS", "http://127.0.0.1:8788").split(",") if x.strip()),
                   oidc_issuer=os.environ.get("STOCK_OIDC_ISSUER", ""), oidc_audience=os.environ.get("STOCK_OIDC_AUDIENCE", ""),
                   oidc_jwks_url=os.environ.get("STOCK_OIDC_JWKS_URL", ""),
                   web_root=Path(__file__).parent / "web" / "dist",
                   schedule_input=Path(os.environ["STOCK_SCHEDULE_INPUT"]) if os.environ.get("STOCK_SCHEDULE_INPUT") else None,
                   schedule_calendar=Path(os.environ["STOCK_SCHEDULE_CALENDAR"]) if os.environ.get("STOCK_SCHEDULE_CALENDAR") else None,
                   schedule_owner=os.environ.get("STOCK_SCHEDULE_OWNER",""))

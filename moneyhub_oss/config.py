from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import auth
from .secretstore import default_store


def _expand(value: str | None, default: Path) -> Path:
    return Path(os.path.expanduser(value)) if value else default


def _origins(raw: str | None) -> tuple[str, ...]:
    return tuple(o.strip().rstrip("/").lower() for o in (raw or "").split(",") if o.strip())


def _networks(raw: str | None) -> tuple[str, ...]:
    items = tuple(o.strip() for o in (raw or "").split(",") if o.strip())
    return items or ("127.0.0.1/32", "::1/128")


def receipts_on(raw: str | None) -> bool:
    """Receipts are on unless MONEYHUB_RECEIPTS says off (0, false, no or off)."""
    return (raw or "").strip().lower() not in ("0", "false", "no", "off")


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a whole number") from None
    if value < minimum:
        raise SystemExit(f"{name} must be at least {minimum}")
    return value


def check_private_dir(path: Path) -> Path:
    if not Path(path).is_absolute():
        raise SystemExit(f"the data dir must be an absolute path: {path}")
    return path


@dataclass
class Config:
    data_dir: Path = field(default_factory=lambda: _expand(os.environ.get("MONEYHUB_DATA_DIR"), Path("/data")))
    bank_db: Path | None = None
    pin: str | None = field(default_factory=lambda: default_store().get("MONEYHUB_PIN"))
    password: str | None = field(default_factory=lambda: default_store().get("MONEYHUB_PASSWORD"))
    password_hash: str | None = field(default_factory=lambda: default_store().get("MONEYHUB_PASSWORD_HASH"))
    origins: tuple[str, ...] = field(default_factory=lambda: _origins(os.environ.get("MONEYHUB_ORIGINS")))
    no_auth: bool = field(default_factory=lambda: os.environ.get("MONEYHUB_NO_AUTH") == "1")
    trusted_proxy: bool = field(default_factory=lambda: os.environ.get("MONEYHUB_TRUSTED_PROXY") == "1")
    trusted_proxy_from: tuple[str, ...] = field(default_factory=lambda: _networks(os.environ.get("MONEYHUB_TRUSTED_PROXY_FROM")))
    bind: str = field(default_factory=lambda: os.environ.get("MONEYHUB_BIND", "127.0.0.1"))
    port: int = field(default_factory=lambda: _int_env("MONEYHUB_PORT", 8151, 1))
    link_helper_env: str | None = field(default_factory=lambda: os.environ.get("MONEYHUB_LINK_HELPER") or None)
    receipts: bool = field(default_factory=lambda: receipts_on(os.environ.get("MONEYHUB_RECEIPTS")))
    receipts_min_free_mb: int = field(default_factory=lambda: _int_env("MONEYHUB_RECEIPTS_MIN_FREE_MB", 5120, 0))
    statements: Path | None = None
    bank_source: str | None = field(default_factory=lambda: os.environ.get("MONEYHUB_BANK_SOURCE") or None)
    notifier: str = field(default_factory=lambda: os.environ.get("MONEYHUB_NOTIFIER") or "none")
    plugins: str = field(default_factory=lambda: os.environ.get("MONEYHUB_PLUGINS", ""))
    agent_rate: int = field(default_factory=lambda: _int_env("MONEYHUB_AGENT_RATE", 60, 1))
    agent_audit_days: int = field(default_factory=lambda: _int_env("MONEYHUB_AGENT_AUDIT_DAYS", 365, 0))
    intake_max_mb: int = field(default_factory=lambda: _int_env("MONEYHUB_INTAKE_MAX_MB", 25, 1))
    receipt_grammar: str = field(default_factory=lambda: "v2" if os.environ.get("MONEYHUB_RECEIPT_GRAMMAR") == "v2" else "v1")
    stale_hours: float = 36.0

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        if self.bank_db is None:
            self.bank_db = _expand(os.environ.get("MONEYHUB_BANK_DB"), self.data_dir / "bank.sqlite")
        if self.statements is None:
            self.statements = _expand(os.environ.get("MONEYHUB_STATEMENTS"), self.data_dir / "bill-statements.jsonl")

    @property
    def link_helper(self) -> bool:
        return self.link_helper_env == "1"

    @property
    def hub_db(self) -> Path:
        return self.data_dir / "hub.sqlite"

    @property
    def session_key(self) -> Path:
        return self.data_dir / "session.key"

    def validate(self) -> "Config":
        check_private_dir(self.data_dir)
        if self.no_auth and self.bind not in ("127.0.0.1", "::1", "localhost"):
            raise SystemExit("MONEYHUB_NO_AUTH is only allowed on loopback")
        if self.no_auth:
            return self
        if self.password is not None and len(self.password) < auth.MIN_PASSWORD:
            raise SystemExit(f"MONEYHUB_PASSWORD must be at least {auth.MIN_PASSWORD} characters")
        if self.password_hash:
            try:
                auth.parse_verifier(self.password_hash)
            except ValueError as e:
                raise SystemExit(f"MONEYHUB_PASSWORD_HASH is not usable: {e}") from None
        # With none of these set, the first visit asks for a password (with a setup code from the server's log).
        return self

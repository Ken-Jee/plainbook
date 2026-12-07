
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .net import PLAID_HOSTS

CLIENT_ID_RE = re.compile(r"^[0-9a-f]{24}$")
REDIRECT_RE = re.compile(r"^https://[a-z0-9.-]+(:[0-9]{2,5})?/[A-Za-z0-9/_.-]*$")


class ConfigError(Exception):
    pass


@dataclass
class Config:
    env: str
    client_id: str
    redirect_uri: str = ""


def validate(cfg: Config) -> Config:
    if cfg.env not in PLAID_HOSTS:
        raise ConfigError(f"env must be one of {sorted(PLAID_HOSTS)}, not {cfg.env!r}")
    if not CLIENT_ID_RE.fullmatch(cfg.client_id or ""):
        raise ConfigError("client_id must be the 24-character Plaid client id")
    if cfg.redirect_uri and not REDIRECT_RE.fullmatch(cfg.redirect_uri):
        raise ConfigError(f"redirect_uri must be an https URL with a path, not {cfg.redirect_uri!r}")
    return cfg


def from_env(environ=None) -> Config:
    env = os.environ if environ is None else environ
    return validate(Config(env=env.get("PLAID_ENV") or "sandbox", client_id=env.get("PLAID_CLIENT_ID") or "",
                           redirect_uri=env.get("PLAID_REDIRECT_URI") or ""))


def check_safe_dir(path: Path) -> None:
    if not Path(path).is_absolute():
        raise ConfigError(f"the data dir must be an absolute path, not {str(path)!r}")

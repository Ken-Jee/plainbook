
import hashlib
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from ..secretstore import EnvSecretStore, SecretError
from ..source import mend

PREFIX = "fernet:1:"
KEY_NAME = "MONEYHUB_BANK_KEY"


class TokenError(Exception):
    pass


class TokenKeyMissing(TokenError):
    pass


class TokenCipher:
    def __init__(self, key: str | bytes):
        key = key.encode() if isinstance(key, str) else bytes(key)
        try:
            self._fernet = Fernet(key)
        except (ValueError, TypeError):
            raise TokenError("the bank key must be a 32-byte url-safe base64 Fernet key") from None

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    @staticmethod
    def fingerprint(key: str | bytes) -> str:
        raw = key.encode() if isinstance(key, str) else bytes(key)
        return hashlib.sha256(raw).hexdigest()[:12]

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            raise TokenError("nothing to encrypt")
        return PREFIX + self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, blob: str) -> str:
        if not isinstance(blob, str) or not blob.startswith(PREFIX):
            raise TokenError("the stored bank credential is not encrypted for this process")
        try:
            return self._fernet.decrypt(blob[len(PREFIX):].encode()).decode()
        except InvalidToken:
            raise TokenError("the stored bank credential cannot be opened with this key") from None

    def rewrap(self, blob: str) -> str:
        return self.encrypt(self.decrypt(blob))


def default_file() -> Path:
    return Path.home() / ".config" / "plainbook" / "bank.key"


def state_dir() -> Path:
    """The sync helper's own folder beside the bank key (see platform::bank_key::state_dir)."""
    got = os.environ.get("MONEYHUB_SYNC_STATE_DIR")
    return Path(got).expanduser() if got else Path.home() / ".config" / "plainbook"


def key_file(environ=None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env[KEY_NAME + "_FILE"]).expanduser() if env.get(KEY_NAME + "_FILE") else default_file()


def load_key(store=None, environ=None) -> str | None:
    env = os.environ if environ is None else environ
    store = store or EnvSecretStore(env)
    try:
        key = store.get(KEY_NAME)
        if key or env.get(KEY_NAME + "_FILE") or not default_file().exists():
            return key
        return EnvSecretStore({KEY_NAME + "_FILE": str(default_file())}).get(KEY_NAME)
    except SecretError as e:
        raise TokenKeyMissing(str(e)) from None


def write_new(path: Path) -> str:
    key = TokenCipher.generate_key()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key + "\n")
    return key


def _locked_rows(bank_db) -> bool:
    if not bank_db or not Path(bank_db).is_file():
        return False
    import sqlite3
    mend(bank_db)
    try:
        conn = sqlite3.connect(f"file:{bank_db}?mode=ro", uri=True)
        try:
            return any(conn.execute(sql).fetchone() for sql in (
                "SELECT 1 FROM items WHERE token_item LIKE 'fernet:%'",
                "SELECT 1 FROM source_settings WHERE id!='helper'"))
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def missing(bank_db) -> bool:
    """The bank key is gone but the bank data holds connections locked with it: the helper waits for a saved
    copy to be brought back (keycopy.py) instead of making a new key that could not open them."""
    return not os.environ.get(KEY_NAME) and not key_file().exists() and _locked_rows(bank_db)


STOP_MISSING = ("STOP: the bank key is missing, but the bank data holds connections locked with it. Bring back a "
                "saved copy on Connections in the app, or put your saved key file back at {path} (or point "
                'MONEYHUB_BANK_KEY_FILE at it) and start again. No copy? See "Lost the bank key" in docs/bank-and-files.md')


def write_restored(data_dir: Path, key: str) -> Path:
    """Writes a bank key brought back from a saved copy where the helper looks for it (never replacing a file)."""
    path = key_file()
    if path.resolve().is_relative_to(Path(data_dir).resolve()):
        raise TokenError("the bank key file is inside the data folder; keep it outside")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(key.strip() + "\n")
    return path


def ensure_key(data_dir: Path, bank_db=None) -> bool:
    """Makes the bank key on the sync helper's first run; refuses when the bank data already holds
    connections locked with a key, since a new one could not open them."""
    if os.environ.get(KEY_NAME):
        return False
    path = key_file()
    if path.exists():
        return False
    if path.resolve().is_relative_to(Path(data_dir).resolve()):
        raise TokenError(f"the bank key file is inside the data folder ({Path(data_dir).resolve()}); keep the bank key "
                         "outside it, where only the sync process can read it")
    if _locked_rows(bank_db):
        raise TokenError(STOP_MISSING.format(path=path))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_new(path)
    return True


def from_secrets(name: str = KEY_NAME, store=None) -> TokenCipher:
    key = load_key(store) if name == KEY_NAME else (store or EnvSecretStore()).get(name)
    if not key:
        raise TokenKeyMissing("no bank key: set MONEYHUB_BANK_KEY or MONEYHUB_BANK_KEY_FILE, or start `plainbook sync "
                              "--watch` once to make one; it belongs to the sync process only")
    return TokenCipher(key)

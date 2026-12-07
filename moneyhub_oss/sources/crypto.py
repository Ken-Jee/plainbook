
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from ..secretstore import EnvSecretStore, SecretError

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


def from_secrets(name: str = KEY_NAME, store=None) -> TokenCipher:
    store = store or EnvSecretStore()
    try:
        key = store.get(name)
    except SecretError as e:
        raise TokenKeyMissing(str(e)) from None
    if not key:
        raise TokenKeyMissing(f"{name} (or {name}_FILE) is not set: the bank credential key belongs to the sync process only")
    return TokenCipher(key)

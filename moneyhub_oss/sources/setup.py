"""The sealed setup channel (see rust/crates/platform/src/setup.rs): the sync helper's keypair and
heartbeat, and bank settings the browser seals to it, stored encrypted in bank.sqlite."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import crypto, keycopy, net, pairing, simplefin, store
from ..source import mend

KINDS = ("simplefin", "plaid")
# Requests about the bank key itself, beside bank settings: lock a copy of it, or bring one back.
KEY_REQUESTS = ("key-copy", "key-restore")
RESTORE_TRIES = 5  # failed key requests allowed per RESTORE_WINDOW_S before the helper waits
RESTORE_WINDOW_S = 900
WRONG_SECRET = "That code didn't open your bank key. Check it and try again."
NOT_CURRENT = "That isn't your current recovery code."
MAX_PLAIN = 4096
INFO = b"plainbook setup v1"
BEAT_S = 30
BAD = "the sealed keys are malformed"
DAMAGED = "saved bank settings are damaged"
MAX_PER_TICK = 4
MAX_PENDING = 8
NONCE_TTL_S = 600
RESULT_TTL_S = 600
TAMPERED = ("the sync helper's published key was changed by something else, so nothing was saved; try again, and if "
            "this keeps happening, check what else can write the helper's folder")
STALE = "these keys were locked for an earlier session of the sync helper; reload the page and try again"
CLIENT_ID_RE = re.compile(r"[0-9a-f]{24}")
REDIRECT_RE = re.compile(r"https://[a-z0-9.-]+(:[0-9]{2,5})?/[A-Za-z0-9/_.-]*")
SETUP_RE = re.compile(r"setup-([0-9a-f]{32})\.json")


class SetupError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise SetupError(BAD)
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise SetupError(BAD) from None


def _raw(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint) \
        if isinstance(key, ec.EllipticCurvePrivateKey) else \
        key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _point(raw: bytes):
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw)
    except ValueError:
        raise SetupError(BAD) from None


def _derive(mine, peer, salt: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=INFO).derive(mine.exchange(ec.ECDH(), peer))


def public_key(key) -> str:
    return _b64(_raw(key))


def seal(public: str, plain: str) -> dict:
    them = _unb64(public)
    eph = ec.generate_private_key(ec.SECP256R1())
    epk = _raw(eph)
    iv = os.urandom(12)
    ct = AESGCM(_derive(eph, _point(them), epk + them)).encrypt(iv, plain.encode(), None)
    return {"v": 1, "epk": _b64(epk), "iv": _b64(iv), "ct": _b64(ct)}


def check(sealed) -> None:
    if not isinstance(sealed, dict) or len(sealed) != 4 or sealed.get("v") != 1 or type(sealed.get("v")) is not int \
            or not all(isinstance(sealed.get(k), str) for k in ("epk", "iv", "ct")):
        raise SetupError(BAD)
    if len(sealed["ct"]) > (MAX_PLAIN + 16) * 4 // 3 + 4:
        raise SetupError("the sealed keys are too large", 413)
    epk, iv, ct = (_unb64(sealed[k]) for k in ("epk", "iv", "ct"))
    if len(epk) != 65 or epk[0] != 4 or len(iv) != 12 or len(ct) < 17:
        raise SetupError(BAD)


def open_sealed(key, sealed) -> dict:
    check(sealed)
    epk, iv, ct = (_unb64(sealed[k]) for k in ("epk", "iv", "ct"))
    try:
        plain = AESGCM(_derive(key, _point(epk), epk + _raw(key))).decrypt(iv, ct, None)
    except Exception:
        raise SetupError("the sealed keys could not be opened; reload the page and try again") from None
    try:
        out = json.loads(plain)
    except ValueError:
        raise SetupError(BAD) from None
    if not isinstance(out, dict):
        raise SetupError(BAD)
    return out


def load(st, cipher, id_: str) -> dict | None:
    row = st.db.execute("SELECT secret FROM source_settings WHERE id=?", (id_,)).fetchone()
    if not row:
        return None
    try:
        value = json.loads(cipher.decrypt(row[0]))
    except ValueError:
        raise SetupError(DAMAGED) from None
    # Each row names itself inside the encryption, so a row copied over another one is refused.
    if not isinstance(value, dict) or value.get("row") != id_:
        raise SetupError(DAMAGED)
    return value


def save(st, cipher, id_: str, kind: str, value: dict) -> None:
    value = {**value, "row": id_}
    st.db.execute("""INSERT INTO source_settings(id, kind, secret, updated_at) VALUES(?,?,?,?)
                     ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, secret=excluded.secret, updated_at=excluded.updated_at""",
                  (id_, kind, cipher.encrypt(json.dumps(value, separators=(",", ":"))), store.now()))
    st.db.commit()


def open_store(bank_db: Path):
    path = Path(bank_db)
    return store.Store(path.parent, name=path.name)


def marks_file() -> Path:
    return crypto.state_dir() / "sources.json"


def marks() -> dict:
    """Sources set up in the app as the helper's own folder records them (see platform::setup::marks)."""
    from ..connections import read_json
    return read_json(marks_file()) or {}


def _write_marks(value: dict) -> None:
    folder = marks_file().parent
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    _write(marks_file(), value)


def forget(bank_db: Path, kind: str) -> bool:
    kept = marks()
    marked = kept.pop(kind, None) is not None
    if marked:
        _write_marks(kept)
    st = open_store(bank_db)
    try:
        gone = st.db.execute("DELETE FROM source_settings WHERE id=?", (kind,)).rowcount
        st.db.commit()
        return gone > 0 or marked
    finally:
        st.close()


def stored_kinds(bank_db: Path) -> list[str]:
    if not Path(bank_db).is_file():
        return []
    mend(bank_db)
    try:
        conn = sqlite3.connect(f"file:{bank_db}?mode=ro", uri=True)
        try:
            return [r[0] for r in conn.execute("SELECT kind FROM source_settings WHERE kind!='helper' ORDER BY kind")]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _set(name: str) -> bool:
    return bool(os.environ.get(name) or os.environ.get(name + "_FILE"))


def env_kind(kind: str) -> bool:
    return os.environ.get("MONEYHUB_BANK_SOURCE") == kind or {
        "plaid": _set("PLAID_CLIENT_ID") or _set("PLAID_SECRET"),
        "simplefin": _set(simplefin.ACCESS_NAME) or _set(simplefin.SETUP_NAME)}.get(kind, False)


def saved(bank_db: Path, kind: str, cipher=crypto.from_secrets) -> dict | None:
    """Settings saved in the app for `kind`, or None (also when the sync process's own settings name it)."""
    if env_kind(kind) or kind not in stored_kinds(bank_db):
        return None
    st = open_store(bank_db)
    try:
        return load(st, cipher(), kind)
    finally:
        st.close()


def _text(plain: dict, name: str, limit: int) -> str:
    value = plain.get(name)
    value = value.strip() if isinstance(value, str) else ""
    if not value or len(value) > limit or any(c.isspace() for c in value):
        raise SetupError(f"{name} is missing or malformed")
    return value


SECRET_FIELD = {"simplefin": "setup_token", "plaid": "secret"}


def settings(kind: str, plain: dict) -> dict:
    if kind == "simplefin":
        token = _text(plain, "setup_token", 4096)
        claim = simplefin.decode_token(token)
        try:
            access = net.simplefin_claim(claim)
        except (net.NetError, net.Refused):
            raise SetupError("SimpleFIN did not accept that setup token. A setup token works once: make a new one "
                             "and try again.") from None
        return {"access_url": access}
    if kind == "plaid":
        client, secret = _text(plain, "client_id", 24), _text(plain, "secret", 200)
        env, redirect = plain.get("env"), plain.get("redirect_uri") or ""
        if not CLIENT_ID_RE.fullmatch(client):
            raise SetupError("the Plaid client ID is the 24-character ID on your Plaid dashboard")
        if env not in ("sandbox", "production"):
            raise SetupError("choose sandbox or production")
        if not isinstance(redirect, str) or (redirect and not REDIRECT_RE.fullmatch(redirect)):
            raise SetupError("Plaid needs an https address for the redirect")
        return {"client_id": client, "secret": secret, "env": env, "redirect_uri": redirect}
    raise SetupError("unknown source")


def _write(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.urandom(8).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh)
    try:
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _probe(folder: Path) -> None:
    """Refuses to start when the helper can't write its own folder: a setup must not spend a SimpleFIN
    token it then can't record."""
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        probe = folder / f".probe-{os.urandom(8).hex()}"
        _write(probe, {})
        probe.unlink()
    except OSError as e:
        raise SetupError(f"the sync helper can't write its own folder {folder} ({e.strerror or e}); it records "
                         "there which sources were set up") from None


class Helper:
    def __init__(self, cfg):
        from ..connections import helper_dir
        from ..heavylock import hold
        self.cfg = cfg
        data = Path(cfg.data_dir).resolve()
        self.public = helper_dir()
        for path, name in ((self.public, "MONEYHUB_HELPER_DIR"), (crypto.state_dir(), "MONEYHUB_SYNC_STATE_DIR")):
            if path.resolve().is_relative_to(data):
                raise SetupError(f"{name} is inside the data folder ({data}); keep it outside, where only the sync "
                                 "process can write")
        _probe(crypto.state_dir())
        self.tries: list[float] = []
        self._open_key()
        if not self._recorded_code():
            print(pairing.banner(pairing.make_code()), flush=True)
        self.dir = Path(cfg.data_dir) / "link"
        for folder in (self.dir, self.public):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
        for p in [*self.dir.glob("setup-*"), *self.dir.glob(".claimed-*")]:
            try:
                p.unlink(missing_ok=True)
            except OSError:  # a folder planted there is left alone, as the Rust helper does
                pass
        self.nonces: list[tuple[str, float]] = []
        self.beat_at = None
        self.heartbeat()

    def _open_key(self) -> None:
        """Opens the bank key, or, when it is missing but the bank data needs it, waits for a saved copy: the
        keypair is then made for this session only, since there is no bank key to keep it under."""
        from ..heavylock import hold
        cfg = self.cfg
        self.restoring = crypto.missing(cfg.bank_db)
        if self.restoring:
            self.raw = self.cipher = self.proof_key = self.fingerprint = None
            self.key = ec.generate_private_key(ec.SECP256R1())
            print("setup: " + crypto.STOP_MISSING.format(path=crypto.key_file()), flush=True)
        else:
            crypto.ensure_key(cfg.data_dir, cfg.bank_db)
            self.raw = crypto.load_key().strip()
            self.cipher = crypto.TokenCipher(self.raw)
            self.proof_key = self.raw.encode()
            self.fingerprint = crypto.TokenCipher.fingerprint(self.raw)
            st = open_store(cfg.bank_db)
            try:
                with hold(cfg.data_dir):
                    self.key = self._keypair(st)
                    keycopy.drop_others(st.db)
            finally:
                st.close()
        self.public_key = public_key(self.key)

    def _recorded_code(self) -> str | None:
        """The hash of the recovery code copy this helper made, from its own record: proven under the bank key, or
        (restoring, with no key to prove it) as found."""
        record = pairing.load(self.proof_key)
        return record.code if record and (record.trusted or self.restoring) else None

    def code_at(self) -> str | None:
        """When the recovery code copy was saved, if there is one the helper made (a copy planted in the bank data is
        neither listed nor counted as saved). While the key is missing, any copy is listed: a restore checks it."""
        if not Path(self.cfg.bank_db).is_file():
            return None
        mend(self.cfg.bank_db)
        try:
            conn = sqlite3.connect(f"file:{self.cfg.bank_db}?mode=ro", uri=True)
        except sqlite3.Error:
            return None
        try:
            found = keycopy.row(conn)
        finally:
            conn.close()
        if not found or not self.restoring and (found["hash"] != self._recorded_code() or found["fingerprint"] != self.fingerprint):
            return None
        return found["at"]

    def _keypair(self, st):
        try:
            got = load(st, self.cipher, "helper")
            if got:
                return serialization.load_pem_private_key(got["pem"].encode(), None)
        except (crypto.TokenError, SetupError, ValueError, KeyError):
            pass
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        save(st, self.cipher, "helper", "helper", {"pem": pem})
        return key

    def heartbeat(self) -> None:
        kept = marks()
        sources = {k: "env" if env_kind(k) else "app" if k in kept else None for k in KINDS}
        now = time.monotonic()
        self.nonces = [(n, at) for n, at in self.nonces if now - at < NONCE_TTL_S]
        nonce = _b64(os.urandom(32))
        self.nonces.append((nonce, now))
        bank_key = {"missing": True} if self.restoring else {"fingerprint": self.fingerprint}
        bank_key.update(docker=Path("/.dockerenv").exists(), code_at=self.code_at())
        _write(self.public / "helper.json", {"version": 1, "heartbeat_at": store.now(), "public_key": self.public_key,
                                             "nonce": nonce, "sources": sources, "bank_key": bank_key})
        self.beat_at = now

    def _take_nonce(self, nonce) -> bool:
        now = time.monotonic()
        self.nonces = [(n, at) for n, at in self.nonces if now - at < NONCE_TTL_S]
        for i, (n, _) in enumerate(self.nonces):
            if isinstance(nonce, str) and nonce and hmac.compare_digest(n, nonce):
                del self.nonces[i]
                return True
        return False

    def _proof(self, kind: str, secret: str) -> str:
        return hmac.new(self.proof_key, f"{kind}:{secret}".encode(), hashlib.sha256).hexdigest()

    def tick(self) -> list[str]:
        from ..connections import read_json
        published = read_json(self.public / "helper.json")
        tampered = (published or {}).get("public_key") != self.public_key
        if tampered:
            print(f"setup: {self.public / 'helper.json'} no longer carries this helper's key; refusing setup requests "
                  "and publishing it again", flush=True)
        names = []
        for path in self.dir.iterdir():
            if SETUP_RE.fullmatch(path.name):
                names.append(path)
            elif path.name.startswith("setup-") and path.name.endswith(".result.json"):
                try:
                    if time.time() - path.lstat().st_mtime > RESULT_TTL_S:
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
        done, taken = [], 0
        for path in sorted(names):
            if taken == MAX_PER_TICK:
                break
            rid = SETUP_RE.fullmatch(path.name).group(1)
            claimed = self.dir / f".claimed-{rid}"
            try:
                os.replace(path, claimed)
            except OSError:  # gone, or something in the way: skip it, answer the rest
                continue
            taken += 1
            req = read_json(claimed)
            source = (req or {}).get("source") or ""
            try:
                if tampered:
                    raise SetupError(TAMPERED)
                if req is None:
                    raise SetupError(BAD)
                self.apply(req)
                result = {"id": rid, "source": source, "state": "done", "error": None}
                if source in KINDS:
                    done.append(source)
            except Exception as e:  # any failure is this request's answer; the helper keeps going
                result = {"id": rid, "source": source, "state": "failed", "error": str(e)[:200]}
            try:
                _write(self.dir / f"setup-{rid}.result.json", result)
            except OSError as e:
                print(f"setup: no answer written for {rid} ({e})", flush=True)
            try:
                claimed.unlink(missing_ok=True)
            except OSError:
                pass
            self.beat_at = None
        if tampered or self.beat_at is None or time.monotonic() - self.beat_at >= BEAT_S:
            self.heartbeat()
        return done

    def apply(self, req: dict) -> None:
        from ..heavylock import hold
        kind = req.get("source")
        if kind not in KINDS + KEY_REQUESTS:
            raise SetupError("unknown source")
        if kind in KEY_REQUESTS:
            self._restore_allowed()
        try:
            plain = open_sealed(self.key, req.get("sealed"))
            if plain.get("source") != kind:
                raise SetupError("the sealed keys are for another source")
            if not self._take_nonce(plain.get("nonce")):
                raise SetupError(STALE)
            if kind == "key-restore":
                return self._restore(plain)
            if kind == "key-copy":
                return self._copy(plain)
        except Exception as e:  # every failed key request counts as a try, as in Rust
            if kind in KEY_REQUESTS:
                self.tries.append(time.monotonic())
            if isinstance(e, pairing.PairingError):
                raise SetupError(str(e)) from None
            raise
        if self.restoring:
            raise SetupError("the bank key is missing: bring back your saved copy first")
        if env_kind(kind):
            raise SetupError("set by server settings")
        kept = marks()
        old = kept.get(kind) if isinstance(kept.get(kind), dict) else None
        if kind in kept:
            given = plain.get("current")
            given = given.strip() if isinstance(given, str) else ""
            proofs = [p for p in ((old or {}).get("proof"), (old or {}).get("pending")) if isinstance(p, str)]
            if not given or not any(hmac.compare_digest(self._proof(kind, given), p) for p in proofs):
                raise SetupError("to replace saved keys, enter the current ones too")
        proof = self._proof(kind, _text(plain, SECRET_FIELD[kind], 4096))
        # The new proof is recorded as pending before anything is claimed or saved: if the record can't be
        # written, nothing is spent; if a later write fails, the record still accepts the keys now saved.
        _write_marks({**kept, kind: {**(old or {}), "pending": proof}})
        try:
            value = settings(kind, plain)
            st = open_store(self.cfg.bank_db)
            try:
                with hold(self.cfg.data_dir):
                    save(st, self.cipher, kind, kind, value)
            finally:
                st.close()
        except BaseException:
            self._restore_mark(kind, old)
            raise
        try:
            _write_marks({**marks(), kind: {"proof": proof, "at": store.now()}})
        except OSError as e:
            print(f"setup: {kind} saved; its record still lists the new keys as pending ({e})", flush=True)

    def _copy(self, plain: dict) -> None:
        """Locks a copy of the bank key under a new recovery code. The owner shows it is them first: with the current
        code when the helper's record says there is one, or else with the pairing code from the helper's log."""
        from ..heavylock import hold
        if self.restoring:
            raise SetupError("the bank key is missing: bring back your saved copy first")
        try:
            owner = keycopy.secret(plain.get("secret"))
        except keycopy.CopyError as e:
            raise SetupError(str(e)) from None
        recorded = self._recorded_code()
        used_code = False
        st = open_store(self.cfg.bank_db)
        try:
            with hold(self.cfg.data_dir):
                if recorded and plain.get("current"):
                    old = keycopy.row(st.db)
                    try:
                        again = keycopy.unwrap(old["blob"], keycopy.secret(plain["current"]), self.fingerprint) \
                            if old and old["hash"] == recorded else None
                    except keycopy.CopyError:
                        again = None
                    if again != self.raw:
                        raise pairing.PairingError(NOT_CURRENT)
                else:
                    pairing.take_code(plain.get("pairing"))
                    used_code = True
                blob = keycopy.wrap(self.raw, owner, self.fingerprint)
                pairing.store(self.proof_key, pairing.blob_hash(blob))
                keycopy.save(st.db, self.fingerprint, blob, store.now())
        finally:
            st.close()
        if used_code:
            pairing.clear_code()

    def _restore_allowed(self) -> None:
        now = time.monotonic()
        self.tries = [t for t in self.tries if now - t < RESTORE_WINDOW_S]
        if len(self.tries) >= RESTORE_TRIES:
            raise SetupError("Too many tries. Wait 15 minutes, then try again.")

    def _restore(self, plain: dict) -> None:
        """Brings the bank key back from the recovery code copy. With the helper's record still in its folder, the
        code alone does it, and only for the key the record was written under, so a key planted in the bank data is
        never adopted. With no record (its own folder was lost too), the pairing code from its log is needed as well.
        The key must also open the copy and then the bank data."""
        if not self.restoring:
            raise SetupError("the bank key is here already; nothing to bring back")
        st = open_store(self.cfg.bank_db)
        try:
            found = keycopy.row(st.db)
        finally:
            st.close()
        if not found:
            raise SetupError("no saved copy")
        record = pairing.load(None)
        recorded = record is not None and record.code is not None
        used_code = False
        if not recorded:
            pairing.take_code(plain.get("pairing"))
            used_code = True
        try:
            owner = keycopy.secret(plain.get("secret"))
        except keycopy.CopyError as e:
            raise SetupError(str(e)) from None
        fingerprint = found["fingerprint"]
        key = keycopy.unwrap(found["blob"], owner, fingerprint)
        if not key or crypto.TokenCipher.fingerprint(key) != fingerprint or not self._opens(key):
            raise SetupError(WRONG_SECRET)
        kept = pairing.load(key.encode())
        if recorded and not (kept and kept.trusted):
            raise SetupError("That copy isn't of the bank key this sync helper had. Nothing was changed.")
        # The record goes first: if the key file then can't be written, a retry with the code alone still works.
        pairing.store(key.encode(), found["hash"])
        try:
            crypto.write_restored(self.cfg.data_dir, key)
            if used_code:
                pairing.clear_code()
            print(f"setup: the bank key was brought back from a saved copy (fingerprint {fingerprint}); check it "
                  "matches the fingerprint you saved", flush=True)
            self.tries = []
            self.nonces = []
            self._open_key()
        except Exception as e:  # the key file may be written: start again clean rather than run half-open
            print(f"setup: STOP: the bank key was brought back but couldn't be opened ({e}); restarting", flush=True)
            raise SystemExit(3) from None

    def _opens(self, key: str) -> bool:
        """Whether this key opens the bank data's locked rows (a copy from another installation doesn't)."""
        try:
            cipher = crypto.TokenCipher(key)
        except crypto.TokenError:
            return False
        mend(self.cfg.bank_db)
        conn = sqlite3.connect(f"file:{self.cfg.bank_db}?mode=ro", uri=True)
        try:
            blobs = [r[0] for r in conn.execute("SELECT secret FROM source_settings UNION ALL "
                                                "SELECT token_item FROM items WHERE token_item LIKE 'fernet:%' LIMIT 4")]
        finally:
            conn.close()
        for b in blobs:
            try:
                cipher.decrypt(b)
                return True
            except crypto.TokenError:
                continue
        return not blobs

    @staticmethod
    def _restore_mark(kind: str, old) -> None:
        try:
            kept = marks()
            if old is None:
                kept.pop(kind, None)
            else:
                kept[kind] = old
            _write_marks(kept)
        except OSError:
            pass

from __future__ import annotations

import hashlib
import html.parser
import json
import os
import re
import struct
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

DIR = "logos"
MANIFEST = "manifest.json"
OVERRIDES = "logo-overrides.json"
MAX_BYTES = 256_000
MAX_PX = 512
PLAID_SUFFIX = ".plaid.com"
FILE_RE = re.compile(r"[0-9a-f]{16}\.(png|jpg|webp)")
TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
SKIP = re.compile(r"\b(deposit|transfer|zelle|venmo|payment|debit|credit|ach|pos|atm|withdrawal|interest|fee|payroll|refund|cash)\b", re.I)
FILLER = {"inc", "llc", "ltd", "corp", "the", "and", "com", "usa", "co"}
PARKED = re.compile(r"for sale|buy this domain|domain (is )?(may be )?for sale|parked|hugedomains|sedo|afternic|dan\.com|godaddy|"
                    r"this domain|coming soon|under construction|marketplace|welcome to|domain name", re.I)

Getter = Callable[[str, int, str], "tuple[str, bytes, str]"]


def file_for(key: str, ext: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16] + "." + ext


def same_site(url: str, domain: str) -> bool:
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and bool(domain) and (host == domain or host.endswith("." + domain))


def plaid_logo_ok(url: str | None) -> bool:
    if not isinstance(url, str):
        return False
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" and (u.hostname or "").lower().endswith(PLAID_SUFFIX) and not u.username and u.port in (None, 443)


def site_domain(v: str | None) -> str | None:
    if not isinstance(v, str):
        return None
    host = v.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0].removeprefix("www.")
    return host if len(host) <= 253 and re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host) else None


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def candidates(name: str) -> list[str]:
    sl = slug(name)
    return [f"{sl}.com"] if len(sl) >= 3 else []


def tokens(name: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", name.lower()) if len(w) >= 3 and w not in FILLER and not w.isdigit()]


def names_merchant(title: str, name: str) -> bool:
    if PARKED.search(title):
        return False
    title = re.sub(r"\b[a-z0-9-]+\.(com|net|org|co|io|us|info|biz)\b", " ", title.lower())
    words = set(re.split(r"[^a-z0-9]+", title))
    toks = tokens(name)
    return bool(toks) and all(t in words for t in toks)


def dims(data: bytes) -> tuple[int, int] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
        c = data[12:16]
        if c == b"VP8X":
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if c == b"VP8L":
            b = int.from_bytes(data[21:25], "little")
            return 1 + (b & 0x3FFF), 1 + ((b >> 14) & 0x3FFF)
        if c == b"VP8 ":
            return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
        return None
    if data.startswith(b"\xff\xd8"):
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                return None
            m, ln = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
            if m in (0xC0, 0xC1, 0xC2):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            i += 2 + ln
    return None


def raster(data: bytes) -> str | None:
    if len(data) > MAX_BYTES:
        return None
    ext = ("png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "jpg" if data.startswith(b"\xff\xd8\xff")
           else "webp" if data.startswith(b"RIFF") and data[8:12] == b"WEBP" else None)
    wh = dims(data) if ext else None
    return ext if wh and 0 < min(wh) and max(wh) <= MAX_PX else None


class Head(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.title, self._in_title, self.icons, self.site = "", False, [], ""

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        rel = a.get("rel", "").lower()
        if tag == "title":
            self._in_title = True
        elif tag == "link" and "icon" in rel:
            size = max([int(x) for x in re.findall(r"(\d+)x\d+", a.get("sizes", ""))] or [0])
            if a.get("href") and not a["href"].lower().split("?")[0].endswith((".svg", ".ico")):
                self.icons.append(("apple-touch-icon" in rel, size, a["href"]))
        elif tag == "meta" and a.get("property", "").lower() == "og:site_name":
            self.site = a.get("content", "")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def merchants(txns: list[dict]) -> list[dict]:
    from .engine import is_spend
    count, names, logo, site = Counter(), {}, defaultdict(Counter), defaultdict(Counter)
    for t in txns:
        k, n = t.get("merchant_key"), t.get("merchant")
        if not k or not n or t.get("role") in ("income", "transfer") or not is_spend(t) or SKIP.search(n):
            continue
        count[k] += 1
        names[k] = n
        if plaid_logo_ok(t.get("logo_url")):
            logo[k][t["logo_url"]] += 1
        if site_domain(t.get("website")):
            site[k][site_domain(t["website"])] += 1
    return [{"key": k, "name": names[k], "logo_url": logo[k].most_common(1)[0][0] if logo[k] else None,
             "website": site[k].most_common(1)[0][0] if site[k] else None} for k, _ in count.most_common()]


class _SameSite(urllib.request.HTTPRedirectHandler):
    domain = ""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not same_site(newurl, self.domain):
            raise urllib.error.HTTPError(newurl, code, "off-site redirect refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def http_get(url: str, limit: int, domain: str) -> tuple[str, bytes, str]:
    if not same_site(url, domain):
        raise ValueError("off-site url refused")
    h = _SameSite()
    h.domain = domain
    opener = urllib.request.build_opener(h)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with opener.open(req, timeout=6.0) as r:
        return r.geturl(), r.read(limit + 1), r.headers.get("Content-Type", "")


def _image(get: Getter, url: str, domain: str) -> bytes | None:
    try:
        final, data, _ = get(url, MAX_BYTES, domain)
    except Exception:  # noqa: BLE001
        return None
    return data if same_site(final, domain) and raster(data) else None


def from_plaid(get: Getter, url: str) -> bytes | None:
    if not plaid_logo_ok(url):
        return None
    host = urllib.parse.urlsplit(url).hostname.lower()
    return _image(get, url, host)


def from_site(get: Getter, domain: str, name: str) -> tuple[bytes | None, str | None, str]:
    try:
        final, body, _ = get(f"https://{domain}/", 1_500_000, domain)
    except Exception as e:  # noqa: BLE001
        return None, None, f"home: {type(e).__name__}"
    if not same_site(final, domain):
        return None, None, "left the site"
    p = Head()
    try:
        p.feed(body[:400_000].decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        pass
    if not names_merchant(p.title + " " + p.site, name):
        return None, None, "title does not name the merchant (or a parked page)"
    icons = sorted(p.icons, key=lambda x: (x[0], x[1]), reverse=True)
    urls = [urllib.parse.urljoin(final, h) for _, _, h in icons] + [urllib.parse.urljoin(final, "/apple-touch-icon.png")]
    for u in urls[:4]:
        if not same_site(u, domain):
            continue
        data = _image(get, u, domain)
        if data:
            return data, u, ""
    return None, None, "no usable icon"


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def cache_dir(data_dir: Path) -> Path:
    d = Path(data_dir) / DIR
    d.mkdir(mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def load_overrides(data_dir: Path) -> dict:
    p = Path(data_dir) / OVERRIDES
    if not p.is_file():
        return {}
    raw = json.loads(p.read_text())
    return {k: (site_domain(v) if v else None) for k, v in raw.items() if isinstance(k, str) and (v is None or isinstance(v, str))}


def enabled() -> bool:
    return os.environ.get("MONEYHUB_LOGOS") == "1"


def run(txns: list[dict], data_dir: Path, *, max_n: int = 60, retry: bool = False, dry_run: bool = False,
        get: Getter | None = None, now: datetime | None = None) -> dict:
    if get is None and not dry_run and not enabled():
        return {"merchants": 0, "disabled": "logo fetching is off (set MONEYHUB_LOGOS=1)"}
    get = get or http_get
    out = cache_dir(data_dir)
    man_p = out / MANIFEST
    man = json.loads(man_p.read_text()) if man_p.is_file() else {}
    over = load_overrides(data_dir)
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    counts = Counter()
    tries = 0
    for m in merchants(txns):
        k, prev = m["key"], man.get(m["key"])
        if prev and (prev.get("file") or not retry) and prev.get("override", "-") == over.get(k, "-") \
                and (prev.get("file") or prev.get("plaid") == m["logo_url"]):
            counts["cached"] += 1
            continue
        if tries >= max_n:
            counts["left"] += 1
            continue
        tries += 1
        if dry_run:
            counts["would_try"] += 1
            continue
        rec = {"at": stamp, "tried": [], "plaid": m["logo_url"]}
        data = src = None
        if k in over:
            rec["override"] = over[k]
            if over[k] is None:
                rec["miss"] = "override: no logo"
            else:
                data, src, why = from_site(get, over[k], m["name"])
                rec["tried"].append("override")
                rec["source"], rec["miss"] = "override", why
        else:
            if m["logo_url"]:
                data, src = from_plaid(get, m["logo_url"]), m["logo_url"]
                rec["tried"].append("plaid")
                rec["source"], rec["miss"] = "plaid", "plaid logo unusable"
            for dom, how in ((m["website"], "website"), *((d, "guess") for d in candidates(m["name"]))):
                if data or not dom or dom in rec.get("domains", []):
                    continue
                rec.setdefault("domains", []).append(dom)
                data, src, why = from_site(get, dom, m["name"])
                rec["tried"].append(how)
                rec["source"], rec["miss"] = how, why
        ext = raster(data) if data else None
        if ext:
            f = file_for(k, ext)
            if prev and prev.get("file") and prev["file"] != f and FILE_RE.fullmatch(prev["file"]):
                (out / prev["file"]).unlink(missing_ok=True)
            _write(out / f, data)
            rec.pop("miss", None)
            rec.update({"file": f, "source_url": src, "sha256": hashlib.sha256(data).hexdigest()})
            counts["found"] += 1
        else:
            if prev and prev.get("file") and k in over:
                if FILE_RE.fullmatch(prev["file"]):
                    (out / prev["file"]).unlink(missing_ok=True)
            elif prev and prev.get("file"):
                rec.update({k2: prev[k2] for k2 in ("file", "source_url", "sha256", "source") if k2 in prev})
            counts["miss"] += 1
        man[k] = rec
    if not dry_run:
        _write(man_p, json.dumps(man, indent=1, sort_keys=True).encode())
    return {"merchants": sum(counts.values()), **{k: counts[k] for k in ("found", "miss", "cached", "would_try", "left") if counts[k]},
            "with_logo": sum(1 for v in man.values() if v.get("file"))}


def index(data_dir: Path) -> dict[str, str]:
    d = Path(data_dir) / DIR
    try:
        man = json.loads((d / MANIFEST).read_text())
    except (OSError, ValueError):
        return {}
    return {k: f"/logos/{v['file']}" for k, v in man.items()
            if isinstance(v, dict) and isinstance(v.get("file"), str) and FILE_RE.fullmatch(v["file"]) and (d / v["file"]).is_file()}


def cached_file(data_dir: Path, name: str) -> tuple[bytes, str] | None:
    if not FILE_RE.fullmatch(name):
        return None
    p = Path(data_dir) / DIR / name
    try:
        if p.is_symlink() or not p.is_file():
            return None
        data = p.read_bytes()
    except OSError:
        return None
    ext = raster(data)
    return (data, TYPES[ext]) if ext and name.endswith("." + ext) else None

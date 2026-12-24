"""Write THIRD_PARTY-rust.md: every crate in the shipped `moneyhub` binary.

    python3 tools/third_party_rust.py
    python3 tools/third_party_rust.py --notices NOTICES

With `--notices PATH` it writes the full notices file instead: the license
texts of every linked crate (read from each crate's own license files, as
cargo fetched them), plus the bundled C code, font and icons. The Dockerfile
runs it in the build stage and ships the result at
/usr/share/doc/plainbook/NOTICES.

By default the scope is the binary the Dockerfile builds:
`cargo build -p server --bin moneyhub --features workers/bundled` on Linux
(x86_64 and aarch64). The release builds pass their own `--features` and
`--target` (for example the static musl build with vendored OpenSSL). Crates reached only through build scripts or procedural
macros run at compile time and are listed separately, since none of their code
is linked into the binary.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "rust" / "Cargo.toml"
OUT = ROOT / "THIRD_PARTY-rust.md"
ROOT_PACKAGE = "server"
FEATURES = "workers/bundled"
TARGETS = ("x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu")
STATIC = ROOT / "moneyhub_oss" / "static"
FALLBACK_TEXTS = ROOT / "tools" / "licenses"  # for crates that ship no license file
LICENSE_FILE = re.compile(r"^(LICEN[CS]E|COPYING|COPYRIGHT|NOTICE|UNLICENSE)", re.I)


def tree(target: str, edges: str, prune: list[str] = ()) -> dict[tuple, tuple]:
    """Packages in `cargo tree` for one target: {(name, version): row}."""
    cmd = ["cargo", "tree", "--locked", "--manifest-path", str(MANIFEST),
           "-p", ROOT_PACKAGE, "--features", FEATURES, "--target", target,
           "-e", edges, "--prefix", "none", "-f", "{p}\t{l}"]
    for spec in prune:
        cmd += ["--prune", spec]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    found = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        pkg, _, license_ = line.partition("\t")
        license_ = license_.removesuffix(" (*)").strip()
        name, version, *rest = pkg.split(" ", 2)
        extra = rest[0] if rest else ""
        if "(/" in extra:  # our own path crates
            continue
        source = "crates.io"
        if "(https://" in extra:
            source = extra[extra.index("(") + 1:].split("#")[0]
        found[(name, version[1:])] = (
            name, version[1:], (license_ or "unknown").replace("/", " OR "), source,
            "(proc-macro)" in extra)
    return found


def walk(target: str) -> tuple[dict, dict]:
    """(linked, build_only) for one target.

    Linked: normal dependencies, not descending into proc-macros.
    Build-only: everything else that normal and build edges reach.
    """
    everything = tree(target, "normal,build")
    macros = sorted(f"{n}@{v}" for (n, v), r in everything.items() if r[4])
    linked = tree(target, "normal", macros)
    build = {k: r for k, r in everything.items() if k not in linked}
    return linked, build


def table(rows: list[tuple[str, str, str, str]]) -> str:
    lines = ["| Crate | Version | License | Source |", "|---|---|---|---|"]
    lines += [f"| {n} | {v} | {l} | {s} |" for n, v, l, s in rows]
    return "\n".join(lines)


def scan() -> tuple[dict, dict]:
    """(linked, build_only) over all shipped targets."""
    linked: dict[tuple, tuple] = {}
    build: dict[tuple, tuple] = {}
    for target in TARGETS:
        got_linked, got_build = walk(target)
        linked.update(got_linked)
        build.update(got_build)
    for k in linked:
        build.pop(k, None)
    return linked, build


def packages() -> dict[tuple, dict]:
    """`cargo metadata` package entries for the shipped targets: {(name, version): pkg}."""
    found = {}
    for target in TARGETS:
        cmd = ["cargo", "metadata", "--locked", "--format-version", "1",
               "--manifest-path", str(MANIFEST), "--features", FEATURES,
               "--filter-platform", target]
        meta = json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)
        found.update({(p["name"], p["version"]): p for p in meta["packages"]})
    return found


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").strip("\n") + "\n"


def license_texts(pkg: dict) -> list[tuple[str, str]]:
    """[(file name, text)] from the crate's own files, else the stock text per SPDX id."""
    crate_dir = Path(pkg["manifest_path"]).parent
    files = sorted(f for f in crate_dir.iterdir() if f.is_file() and LICENSE_FILE.match(f.name))
    if pkg.get("license_file"):
        extra = (crate_dir / pkg["license_file"]).resolve()
        if extra.is_file() and extra not in files:
            files.append(extra)
    if files:
        return [(f.name, read(f)) for f in files]
    ids = set(re.findall(r"[A-Za-z0-9.+-]+", pkg.get("license") or "")) - {"OR", "AND", "WITH"}
    stock = [(f"{i} (standard text)", read(FALLBACK_TEXTS / f"{i}.txt"))
             for i in sorted(ids) if (FALLBACK_TEXTS / f"{i}.txt").is_file()]
    if not stock:
        raise SystemExit(f"no license text for {pkg['name']} {pkg['version']} ({pkg.get('license')}); "
                         f"add one under {FALLBACK_TEXTS.relative_to(ROOT)}/")
    return stock


def crate_dir(pkgs: dict, name: str) -> Path | None:
    dirs = sorted(Path(p["manifest_path"]).parent for (n, _), p in pkgs.items() if n == name)
    return dirs[-1] if dirs else None


def bundled(pkgs: dict) -> list[tuple[str, str]]:
    """[(heading, body)] for the non-Rust code and assets inside the binary."""
    out = []
    sqlite = crate_dir(pkgs, "libsqlite3-sys")
    if sqlite:
        header = (sqlite / "sqlite3" / "sqlite3.h").read_text(errors="replace")
        version = re.search(r'#define SQLITE_VERSION\s+"([^"]+)"', header).group(1)
        out.append((f"SQLite {version} (compiled in by {sqlite.name}, bundled feature)",
                    "The author disclaims copyright to this source code. SQLite is in the\n"
                    "public domain; see https://sqlite.org/copyright.html\n"))
    mimalloc = crate_dir(pkgs, "libmimalloc-sys")
    if mimalloc:
        src = mimalloc / "c_src" / "mimalloc" / "v3"  # the crate builds v3 unless asked for v2
        version = re.search(r"#define MI_MALLOC_VERSION (\d+)", (src / "include" / "mimalloc.h").read_text()).group(1)
        version = f"{int(version) // 10000}.{int(version) // 100 % 100}.{int(version) % 100}"
        out.append((f"mimalloc {version} (compiled in by {mimalloc.name}), MIT", read(src / "LICENSE")))
    zlib = crate_dir(pkgs, "libz-sys")
    if zlib and (zlib / "src" / "zlib" / "LICENSE").is_file():
        out.append((f"zlib (bundled by {zlib.name}; compiled in only when no system zlib is found), Zlib",
                    read(zlib / "src" / "zlib" / "LICENSE")))
    ring = crate_dir(pkgs, "ring")
    if ring:
        out.append((f"ring C and assembly code (compiled in by {ring.name}), Apache-2.0 AND ISC",
                    "Covered by the ring license files listed with the ring crate below\n"
                    "(LICENSE, LICENSE-BoringSSL, LICENSE-other-bits).\n"))
    openssl = crate_dir(pkgs, "openssl-src")
    if openssl and (openssl / "openssl" / "LICENSE.txt").is_file():
        out.append((f"OpenSSL (built from source and linked in by {openssl.name}, vendored-openssl feature), Apache-2.0",
                    read(openssl / "openssl" / "LICENSE.txt")))
    if any(t.endswith("-musl") for t in TARGETS):
        out.append(("musl libc (linked in statically by Rust's *-linux-musl targets), MIT",
                    read(FALLBACK_TEXTS / "musl-MIT.txt")))
    out.append(("Inter font (embedded in the binary), SIL Open Font License 1.1",
                read(STATIC / "fonts" / "OFL.txt")))
    out.append(("Lucide icons (embedded in the binary), ISC, with portions from Feather under MIT",
                read(STATIC / "LICENSE-lucide.txt")))
    return out


def notices(path: Path) -> int:
    linked, _ = scan()
    pkgs = packages()
    groups: dict[str, list] = {}  # normalized text hash -> [text, [(crate, version, file)]]
    for key in sorted(linked):
        for fname, text in license_texts(pkgs[key]):
            digest = hashlib.sha256(" ".join(text.split()).encode()).hexdigest()
            groups.setdefault(digest, [text, []])[1].append((*key, fname))
    ordered = sorted(groups.values(), key=lambda g: g[1][0])
    rule = "=" * 78
    parts = [f"""Plainbook third-party notices
{rule}

Plainbook is licensed under the GNU Affero General Public License v3.0 or
later (see the LICENSE file shipped with it). The `moneyhub` binary also contains
the third-party code and assets below, under the licenses reproduced here.

Generated by `python3 tools/third_party_rust.py --notices NOTICES` from
rust/Cargo.lock and the crates' own license files. Scope: the binary as the
Dockerfile builds it (`-p server --features {FEATURES}`) for
{" and ".join(TARGETS)}.

Part 1: bundled C code, font and icons
Part 2: the {len(linked)} Rust crates linked into the binary
Part 3: license texts ({len(ordered)} distinct), each with the crates it covers
"""]
    parts.append(f"\n{rule}\nPart 1: bundled C code, font and icons\n{rule}\n")
    for heading, body in bundled(pkgs):
        parts.append(f"\n--- {heading}\n\n{body}")
    parts.append(f"\n{rule}\nPart 2: Rust crates linked into the binary\n{rule}\n\n")
    for key in sorted(linked):
        name, version, license_, source, _ = linked[key]
        repo = pkgs[key].get("repository") or ""
        parts.append(f"{name} {version}: {license_} ({source}{', ' + repo if repo else ''})\n")
    parts.append(f"\n{rule}\nPart 3: license texts\n{rule}\n")
    for i, (text, users) in enumerate(ordered, 1):
        used = "\n".join(f"  {n} {v} ({f})" for n, v, f in users)
        parts.append(f"\n--- License text {i} of {len(ordered)}, used by:\n{used}\n\n{text}")
    path.write_text("".join(parts), encoding="utf-8")
    print(f"wrote {path}: {len(linked)} crates, {len(ordered)} distinct license texts, "
          f"{path.stat().st_size // 1024} KiB")
    return 0


def main() -> int:
    global FEATURES, TARGETS
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--notices", type=Path, metavar="PATH",
                        help="write the full notices file to PATH instead of THIRD_PARTY-rust.md")
    parser.add_argument("--features", default=FEATURES,
                        help=f"cargo features of the build to describe (default {FEATURES})")
    parser.add_argument("--target", action="append", metavar="TRIPLE",
                        help=f"target of the build to describe; repeatable (default {' and '.join(TARGETS)})")
    args = parser.parse_args()
    FEATURES = args.features
    TARGETS = tuple(args.target or TARGETS)
    if args.notices:
        return notices(args.notices)
    linked, build = scan()

    linked_rows = sorted(r[:4] for r in linked.values())
    build_rows = sorted(r[:4] for r in build.values())

    OUT.write_text(f"""# Third-party Rust crates

Generated by `python3 tools/third_party_rust.py`; do not edit by hand.
Rerun it after any change to `rust/Cargo.lock`. See [THIRD_PARTY.md](THIRD_PARTY.md)
for bundled C code, fonts, icons and container images.

Scope: the `moneyhub` binary as the Dockerfile builds it
(`-p server --features {FEATURES}`) for {" and ".join(TARGETS)}.
`A OR B` means the crate is offered under either license.

## Linked into the binary ({len(linked_rows)} crates)

{table(linked_rows)}

## Build-time only ({len(build_rows)} crates)

Build scripts and procedural macros. They run while compiling and are not
linked into the binary.

{table(build_rows)}
""")
    print(f"wrote {OUT.relative_to(ROOT)}: {len(linked_rows)} linked, {len(build_rows)} build-time")
    return 0


if __name__ == "__main__":
    sys.exit(main())

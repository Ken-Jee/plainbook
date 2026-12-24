# Third-party components

Plainbook is AGPL-3.0-or-later. Everything below is under a license that
allows it to be distributed as part of, or alongside, an AGPL-3.0-or-later
work. `cargo deny --manifest-path rust/Cargo.toml --all-features check licenses`
enforces the Rust side against the allow-list in [rust/deny.toml](rust/deny.toml).

## Notable components

| Component | Version | Where it ends up | How | License |
|---|---|---|---|---|
| SQLite | 3.54.1 | `moneyhub` binary | compiled from source and statically linked (`libsqlite3-sys`, `bundled` feature) | Public domain |
| mimalloc | 3.3.2 | `moneyhub` binary | compiled from source and statically linked (`libmimalloc-sys`); the memory allocator of the static Linux build | MIT |
| ring (BoringSSL-derived C and assembly) | 0.17.14 | `moneyhub` binary | compiled from source and statically linked (TLS for `rustls`) | Apache-2.0 AND ISC |
| zlib | system, or 1.4 bundled | `moneyhub` binary | `libz-sys` links the system zlib when `pkg-config` finds it (the Docker build does) and otherwise compiles its bundled copy statically | Zlib |
| OpenSSL | 3.6.3 | `moneyhub` binary | release programs: compiled from source and statically linked (`openssl-src`, `vendored-openssl` feature); a plain local build links the system library | Apache-2.0 |
| Mozilla CA root certificates | `webpki-roots` 1.0.11 | `moneyhub` binary | compiled in as data | CDLA-Permissive-2.0 |
| Inter 4 (from Fontsource @fontsource-variable/inter 5.2.5) | latin variable subset | `moneyhub_oss/static/fonts`, embedded in the binary | bundled file | SIL Open Font License 1.1 ([OFL.txt](moneyhub_oss/static/fonts/OFL.txt)) |
| Lucide icons | inline SVG paths | `moneyhub_oss/static`, embedded in the binary | copied into source | ISC, with portions from Feather under MIT ([LICENSE-lucide.txt](moneyhub_oss/static/LICENSE-lucide.txt)) |
| cryptography | latest from PyPI | Python package, `plugins` image | runtime dependency; its wheels bundle OpenSSL 3 | Apache-2.0 OR BSD-3-Clause (bundled OpenSSL: Apache-2.0) |
| cffi, pycparser | latest from PyPI | `plugins` image | dependencies of cryptography | MIT; BSD-3-Clause |
| Tesseract OCR | Debian bookworm `tesseract-ocr` | OCR image (`Dockerfile.ocr`) | separate program run as a subprocess | Apache-2.0 |
| Tesseract English data | Debian bookworm `tesseract-ocr-eng` | OCR image | data files | Apache-2.0 |
| Leptonica | Debian bookworm `liblept5` | OCR image | library of Tesseract | BSD-2-Clause |

Plaid Link JavaScript is loaded from Plaid's CDN at run time when a user
connects a bank. It is not bundled or distributed with Plainbook.

## Rust crates

[THIRD_PARTY-rust.md](THIRD_PARTY-rust.md) lists every crate in the shipped
`moneyhub` binary with its version and license, plus the build-time-only crates
(build scripts and procedural macros). Regenerate it with:

```sh
python3 tools/third_party_rust.py
```

## License notices in the images

Every image carries `/usr/share/doc/plainbook/NOTICES`: the full license text
of each crate linked into `moneyhub`, plus SQLite, mimalloc, ring, zlib, the
font and the icons, and `/usr/share/doc/plainbook/LICENSE` (AGPL-3.0). The
Docker build stage generates NOTICES from the crates it just compiled. To
produce the same file locally (after a `cargo build` has fetched the crates):

```sh
python3 tools/third_party_rust.py --notices NOTICES
```

Crates that ship no license file get the standard text from `tools/licenses/`;
the script stops with an error if a crate needs a text that is not there.

## Python

The `moneyhub_oss` reference package needs only `cryptography` at run time.
Optional and test-only: `playwright` (Apache-2.0; `browser` and `test` extras)
and `pyyaml` (MIT; `test` extra). Neither ships in an image.

## Container images

The images are built from official base images and Debian packages. Each
package's license is in `/usr/share/doc/<package>/copyright` inside the image,
and Debian publishes the matching source at <https://sources.debian.org>.

| Image (Dockerfile target) | Base | Added packages |
|---|---|---|
| `runtime` / `core` | `debian:bookworm-slim` | `ca-certificates` (MPL-2.0 data, GPL-2.0-or-later scripts), `curl` (curl license), `libssl3` (Apache-2.0) |
| `plugins` | `python:3.12-slim-bookworm` (CPython: PSF-2.0) | as above, plus `cryptography` from PyPI |
| OCR (`Dockerfile.ocr`) | the image above | `tesseract-ocr`, `tesseract-ocr-eng` and their Debian dependencies |

The build stage (`rust:1.99.1-bookworm`) is not distributed.

## Apple app

`native/Plainbook` uses only Apple system frameworks (Foundation, Security,
SwiftUI, WidgetKit). It has no Swift packages or vendored code.

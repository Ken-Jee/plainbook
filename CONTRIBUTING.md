# Contributing

Thanks for helping. Small, tested pull requests are easiest to review.

- Sign off every commit with `git commit -s` ([Developer Certificate of Origin](https://developercertificate.org)).
- Plainbook is licensed under AGPL-3.0-or-later. By contributing, you agree that your work uses that license and that the maintainer may also offer it under another OSI-approved license later.
- Coding agents: start with [AGENTS.md](AGENTS.md).

## Set up and run tests

You need Rust 1.99.1+, a C compiler, `pkg-config`, OpenSSL development headers, Python 3.12+, and Node 22+ on `PATH`.

One-time setup from the repo root:

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m playwright install --with-deps chromium webkit
```

`--with-deps` asks for `sudo` to install browser libraries. Without `sudo`, omit it: Chromium usually works, and WebKit will tell you which libraries are missing.

Run the full test suite:

```sh
tools/test-all.sh
```

It builds the release binaries, runs every test group in order, logs each step, and prints a summary. Run specific groups like `tools/test-all.sh python js`. A skipped test is not a pass — check the skip counts in the summary. All tests use made-up data in temp folders and never contact live banks, push servers, or the internet.

| Group | What it runs |
|---|---|
| `rust` | Release build into `rust/target/release`, then `cargo test --workspace` |
| `python` | `.venv/bin/python -m unittest`: Python reference, style rules, and browser tests |
| `js` | `node --test 'tests/js/*.test.mjs'` |
| `contracts` | HTTP, owner/assistant, and MCP contract checks against the Rust server |
| `native-browser` | Browser tests for recurring, figures, Home, and Paychecks against the Rust server |
| `native-scripts` | End-to-end `tests/native_*.py` scripts, including identity and permissions upgrades from the checked pre-identity database in `tests/data/pre-identity.sql` |
| `native-checks` | `tools.native_checks` parity checks against the Rust binaries |

**Notes when running tests by hand:**
- If WebKit upload tests fail with `"Offline: not sent"`, set `GIO_USE_NETWORK_MONITOR=base` (which `tools/test-all.sh` sets automatically).
- Native scripts expect sibling binaries next to `moneyhub` and the repo root on `PYTHONPATH`:
  ```sh
  PYTHONPATH=. .venv/bin/python tests/native_alerts.py rust/target/release/moneyhub
  ```
- Python (`moneyhub_oss/`) is a test reference copy and optional plugin host, not the production server. Setting `MONEYHUB_TEST_NATIVE_BIN` runs the shared browser tests against the Rust binary (using Python only to seed temporary made-up databases).

### Run the Python tests with WebKit in Docker

If your machine lacks WebKit's libraries, run this from the repo root. It tests the latest commit and stops if WebKit cannot open a blank page. To repeat a CI run, set `pw` to the Playwright version in its log.

```sh
pw=1.66.0
git archive HEAD | docker run --rm -i --shm-size=1g -e PW="$pw" -w /repo \
  "mcr.microsoft.com/playwright/python:v${pw}-noble" bash -ec '
    tar -xf -
    python -m pip install -e ".[test]" "playwright==$PW"
    python -m playwright screenshot --browser webkit about:blank /tmp/webkit.png
    PYTHON=python tools/test-all.sh python
  '
```

## Developing screens and schemas

Test screen edits live against made-up data (PIN `demo`, http://127.0.0.1:8151):

```sh
MONEYHUB_DATA_DIR="$PWD/data" MONEYHUB_STATIC="$PWD/moneyhub_oss/static" rust/target/release/moneyhub demo
```

Release binaries embed `moneyhub_oss/static/`; `MONEYHUB_STATIC` loads edits directly from disk.

- After visible UI changes, update docs images with `.venv/bin/python tools/docs_screenshots.py rust/target/release/moneyhub`.
- After changing the rebuild schema, regenerate Rust types with `python3 tools/contract_types.py` (checked by `hub-data` unit tests).

## Code layout

- `rust/crates/server` — HTTP server, sign-in, sessions, owner/assistant routes, and CLI.
- `rust/crates/hub-store` — settings, read-only bank access, and numbered DB migrations.
- `rust/crates/rebuild`, `views`, `receipts` — data model, API responses, and receipt parsing.
- `rust/crates/platform` — bank sources, assistant keys/audit/MCP, file intake, plugins, backups, and scheduler.
- `rust/crates/workers` — background receipt processing and notification delivery.
- `moneyhub_oss/static` — web screens (plain HTML/CSS/JS, no build step).
- `moneyhub_oss` — Python test reference and optional plugin host.

**Core invariants:** the web app opens `bank.sqlite` read-only (only sync/import writes it). User edits live in `hub.sqlite`. Money is integer cents; stored timestamps are UTC. Core code never calls AI models. Run only one app per data folder; both Rust and Python refuse unknown schema versions.

## Adding a bank source

Implement new sources in both Rust (`rust/crates/platform/src/sources.rs`) and the Python reference (`moneyhub_oss/sources/__init__.py`), selectable via `MONEYHUB_BANK_SOURCE`. A source runs only in the sync helper (never in the web app) and implements `name` + `sync(cfg)` returning `added`, `modified`, and `removed` counts (errors are recorded by `syncer.run` instead of crashing).

- **No duplicates:** running sync twice must never duplicate rows.
- **Keep keys in the sync helper:** read secrets via `secretstore.default_store()`, encrypt stored tokens with `sources/crypto.py` and `MONEYHUB_BANK_KEY`, and never write plaintext tokens to `bank.sqlite`, logs, or tests.
- **Match the schema:** write only `bank.sqlite` and sync state in the format `moneyhub_oss/source.py` expects (integer cents in Plaid's sign convention; `MoneySource.transactions()` flips the sign).
- **Lock down HTTP calls:** follow `sources/net.py` (allowed HTTPS hosts/paths only, no redirects, timeouts, redact tokens and account numbers from logs).
- **Test against a fake server**, never a live bank (`tests/fakeplaid.py`, `tests/fakelink.py`), covering initial/repeat sync, add/modify/remove, moving cursors, bank errors, timeouts, redirects, secret redaction, and older schemas.
- Add the new source to [docs/bank-and-files.md](docs/bank-and-files.md#connect-a-bank).

## Adding a plugin

A plugin is a Python module with a `register(registry)` function that adds CLI commands or read-only HTTP routes. Enable it with `MONEYHUB_PLUGINS=plugins.yourplugin` (comma-separated). Broken plugins are skipped and shown at `GET /api/plugins` without crashing Plainbook.

```python
def register(registry):
    registry.add_command("hello", run, "say hello")                          # handler(argv, cfg) -> exit code
    registry.add_route("hello-stats", stats, permission="owner.financial.read")  # handler(view, query) -> JSON
```

- Names must match `[a-z][a-z0-9-]{0,39}` and cannot conflict with built-in or other plugin names.
- Routes are served at `GET /api/plugins/<name>` with a read-only `view.data()` model; errors return `502`.
- HTTP routes must declare `permission="owner.financial.read"` and be enabled by the operator (otherwise they return `403`). This permission is for the sole owner only, not shared or untrusted viewers.
- **Plugins are fully trusted code, not a sandbox.** Only install plugins you would run yourself.
- The plugin host runs from `/` with `python -P`, a restricted environment, and a 30-second timeout per server call (put plugins on `PYTHONPATH`; see [Optional Python plugins](docs/install.md#optional-python-plugins)).
- No AI model calls, no background threads, no direct database writes, and never log query strings or tokens.
- Add tests with made-up data in `tests/test_seams.py` or `tests/test_<plugin>.py`.

## House rules

- **Made-up data only.** Never commit real bank data, account numbers, receipts, statements, tokens, store exports, or secrets. If real data enters git history, stop and tell the maintainer rather than rewriting history blindly.
- **Clean code.** Favor clear code, tests, and short docstrings over long comments or commented-out code.
- **New dependencies** require a clear reason, a license entry in [THIRD_PARTY.md](THIRD_PARTY.md), and a test.
- Before pushing: `git status` shows only intended files, the test suite passes (with any skips explained), and new behavior has tests.

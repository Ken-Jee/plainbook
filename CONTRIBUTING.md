# Contributing

Thanks for helping. Small, tested changes are easiest to review.

Sign off every commit with `git commit -s` (the [Developer Certificate of Origin](https://developercertificate.org)).

Plainbook is licensed under AGPL-3.0-or-later. By contributing, you agree that your contribution is licensed the same way, and that the maintainer may also offer it under another OSI-approved license later.

## Set up and run the tests

You need Rust 1.99.1 or newer, a C compiler, pkg-config, the OpenSSL development headers, Python 3.12 or newer and Node 22 or newer on `PATH`.

Set up once, from the repository root:

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m playwright install --with-deps chromium webkit
```

`--with-deps` installs the libraries the browsers need and asks for sudo. Without sudo, drop it: Chromium usually runs, and WebKit names the libraries it is missing.

Run the full suite:

```sh
tools/test-all.sh
```

It builds the native binaries, then runs every group in order, keeps a log per step and ends with a summary. Run some groups with `tools/test-all.sh python js`. A skipped test is not a pass, so read the skip counts in the summary. Tests use made-up data and temporary folders, and never reach a real bank, push service or the internet.

The groups, to run one by hand:

| Group | What it checks |
|---|---|
| `rust` | Builds every release binary into `rust/target/release`, then `cargo test --workspace` |
| `python` | `.venv/bin/python -m unittest`: the Python reference, the design rules and the browser tests |
| `js` | `node --test 'tests/js/*.test.mjs'` |
| `contracts` | Sends the selected HTTP, owner/agent and MCP contracts to the native server |
| `native-browser` | Runs the recurring, figure, dashboard and planner browser classes against the native server |
| `native-scripts` | The `tests/native_*.py` end-to-end scripts against the native server |
| `native-checks` | The `tools.native_checks` parity checks against the native binaries |

If WebKit upload tests fail with "Offline: not sent", the machine's NetworkManager says it is disconnected. `tools/test-all.sh` sets `GIO_USE_NETWORK_MONITOR=base` for that; set it yourself when you run WebKit tests by hand.

`tools/test-all.sh` holds the exact commands. The native scripts expect the other binaries next to `moneyhub` and the repository root on `PYTHONPATH`, for example:

```sh
PYTHONPATH=. .venv/bin/python tests/native_alerts.py rust/target/release/moneyhub
```

The Python package is a reference copy the tests compare the Rust app against, and it hosts optional plugins. In the contract checks, Python provides synthetic fixture setup and independent database observations. In the `native-browser` group, `MONEYHUB_TEST_NATIVE_BIN` points the shared server fixtures at the native binary; their Python helpers only seed temporary synthetic stores, and HTTP requests and browser pages go to Rust. Without it, those classes use the Python reference server.

To work on the screens with the native app:

```sh
MONEYHUB_DATA_DIR="$PWD/data" MONEYHUB_STATIC="$PWD/moneyhub_oss/static" rust/target/release/moneyhub demo
```

Open http://127.0.0.1:8151 (PIN `demo`). The installed binary embeds the same assets; `MONEYHUB_STATIC` lets a development build read files from the checkout.

After a visible change, retake the README and docs images with `.venv/bin/python tools/docs_screenshots.py rust/target/release/moneyhub`.

After updating the public rebuild schema, regenerate its Rust types with `python3 tools/contract_types.py`. The hub-data unit test checks that the synthetic sample round-trips without losing fields.

## How the code fits together

- `rust/crates/server`: HTTP, sign-in, sessions, owner/agent routes and CLI commands.
- `rust/crates/hub-store`: config, read-only bank access and the numbered app-store migrations.
- `rust/crates/rebuild`, `views`, `receipts`: the data model, screen responses and receipt rules.
- `rust/crates/platform`: bank sources, agent scopes/audit/MCP, intake, plugins, backups and scheduling.
- `rust/crates/workers`: receipt processing and notification delivery outside request handlers.
- `moneyhub_oss/static`: the shared browser app, with no JavaScript build step.
- `moneyhub_oss`: the Python reference copy the tests compare against, and the optional Python plugin host.

The web app opens `bank.sqlite` read-only. Only bank sync and imports write it. Edits go to `hub.sqlite`. Money is whole cents; stored timestamps are UTC. The public core makes no AI model calls. Run one app at a time against a data folder; both the Rust app and the Python reference refuse an unknown schema.

## Adding a bank source

The app's bank sources are Rust, in `rust/crates/platform/src/sources.rs`; the Python reference keeps a matching copy that the tests compare against. Add a source to both, following the rules below.

A source fetches transactions and writes `bank.sqlite`. It runs in the sync worker, never in the web
app. It's a class with a `name` and a `sync(cfg)` method that returns counts (`added`, `modified`,
`removed`). Register it in `moneyhub_oss/sources/__init__.py` and pick it with
`MONEYHUB_BANK_SOURCE`. If `sync` raises, `syncer.run` records a failed run instead of crashing.

- **No duplicates:** syncing twice must not add rows twice.
- **Keys stay in the sync worker.** Read them through `secretstore.default_store()` and encrypt any you
  store with `sources/crypto.py` and `MONEYHUB_BANK_KEY`. Never write a plain token to `bank.sqlite`, a
  log or a test.
- **Same schema:** write only `bank.sqlite` and sync state, in the shape `moneyhub_oss/source.py` reads.
  Amounts are whole cents in Plaid's sign convention; `MoneySource.transactions()` flips the sign.
- **Pin the hosts.** Follow `sources/net.py`: allowed paths only, HTTPS host check, no redirects, a
  timeout, and tokens and long numbers removed from anything logged.
- **Test against a stand-in**, never a real bank (`tests/fakeplaid.py`, `tests/fakelink.py`). Cover the
  first and repeat sync; added, changed and removed rows; a moving cursor; a bank error; a timeout; a
  redirect; hiding secrets; and an older database.
- Add it to the table in [docs/bank-and-files.md](docs/bank-and-files.md#connect-a-bank).

## Adding a plugin

A plugin is a Python module with a `register(registry)` function. It can add commands and read-only
web routes. Turn it on with `MONEYHUB_PLUGINS=plugins.yourplugin` (comma-separated). A broken plugin
is skipped and listed at `GET /api/plugins`; it doesn't stop the app.

```python
def register(registry):
    registry.add_command("hello", run, "say hello")   # handler(argv, cfg) -> exit code
    registry.add_route("hello-stats", stats, permission="owner.financial.read")          # handler(view, query) -> JSON
```

- Names match `[a-z][a-z0-9-]{0,39}` and can't reuse a built-in or another plugin's name.
- Routes are served at `GET /api/plugins/<name>`. `view.data()` is the read-only data model. An error
  in a handler becomes a `502`.
- Native HTTP routes require an explicit `owner.financial.read` permission declaration and a module enabled by the local operator. Undeclared or unknown capabilities remain registered but return `403` before receiving a financial snapshot. A registered name alone does not grant access. This capability is for the sole owner; it is not a promise of safe viewer or shared execution.
- Plugins are trusted code, not a sandbox: install only what you'd run yourself.
- The native app runs the plugin host from `/` with `python -P` and an allow-listed environment, so
  put your plugin folder on `PYTHONPATH` (the working folder is not searched). A handler must answer
  within 30 seconds or the host is stopped. See [the install guide](docs/install.md#optional-python-plugins).
- Keep them predictable: no AI model calls, no threads, no direct writes to either database, and no
  logging of query strings or tokens.
- Add tests in `tests/test_seams.py` or a new `tests/test_<plugin>.py`, with made-up data.

## House rules

- **Made-up data only.** Never commit real bank data, account numbers, receipts, statements, tokens,
  store exports or any secret.
- **Code over comments.** Keep code, tests and short docstrings; no long comments, notes or
  commented-out code.
- **New dependencies** need a reason, a license line in [THIRD_PARTY.md](THIRD_PARTY.md) and a test.
- `git status` shows only the files you meant to change.

Before you push: the suite passes (or every skip is explained) and new behaviour has a test. If real
data is already in the history, stop and tell the maintainer; rewriting history is destructive.

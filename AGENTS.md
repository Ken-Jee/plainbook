# Plainbook — guide for coding agents

Plainbook is an open-source, self-hosted money app (bank sync, spending, bills and subscriptions, monthly plans, net worth, and an API/MCP server for AI assistants).

## Key rules

- **Rust is what ships.** The real app is the `plainbook` program built from `rust/` (also built as `moneyhub`, its old name, which tests and scripts use). It embeds the web screens in `moneyhub_oss/static/` (plain HTML, CSS, and JS — no JS build step).
- **Keep Python in sync.** `moneyhub_oss/` is a test reference copy and optional plugin host, not the production server. When you change behavior, routes, or user-facing server messages, update both Rust and Python and update tests.
- **Made-up data only.** Never commit real financial data, account numbers, receipts, statements, or secrets. Tests must never contact real banks or external services.
- **Bank keys stay isolated.** Only the sync helper (`plainbook sync --watch` / `sync` service) may hold bank keys. Only sync and file import write `bank.sqlite` (file import runs in the jobs service, or in the web app when jobs isn't running). Otherwise the web app reads `bank.sqlite` read-only and stores edits in `hub.sqlite`.
- **Whole cents and UTC.** Store money as integer cents and timestamps in UTC. Plainbook's core makes no AI model calls.
- **Sign off commits** with `git commit -s`.

## Build and test

Run the full test suite (requires Rust 1.99.1+, Python 3.12+ in `.venv`, Node 22+, Playwright):

```sh
tools/test-all.sh
```

Run individual groups:

```sh
tools/test-all.sh rust python js contracts native-browser native-scripts native-checks
```

Quick targeted checks:

```sh
.venv/bin/python -m unittest discover -s tests -t .   # Python reference and browser tests
node --test 'tests/js/*.test.mjs'                     # JS unit tests
cargo test --workspace --manifest-path rust/Cargo.toml --locked --features workers/bundled
```

Try screen edits live with made-up data (PIN `demo`, http://127.0.0.1:8151):

```sh
MONEYHUB_DATA_DIR="$PWD/data" MONEYHUB_STATIC="$PWD/moneyhub_oss/static" rust/target/release/moneyhub demo
```

## Where to look

- Code layout, test setup, adding bank sources or plugins: [CONTRIBUTING.md](CONTRIBUTING.md)
- Security model and strict boundaries: [SECURITY.md](SECURITY.md)
- AI assistant API and MCP setup: [docs/ai-agents.md](docs/ai-agents.md)
- All settings and CLI commands: [docs/reference.md](docs/reference.md)
- User guides: [docs/install.md](docs/install.md), [docs/bank-and-files.md](docs/bank-and-files.md), [docs/paychecks.md](docs/paychecks.md), [docs/manual-valuations.md](docs/manual-valuations.md)

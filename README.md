<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/plainbook-lockup-on-dark.svg">
    <img alt="Plainbook" src="docs/images/plainbook-lockup.svg" height="44">
  </picture>
</h1>

**Your money in one private app that runs on your own computer.**

See what you can spend until payday, keep bills and subscriptions in view, and let AI assistants
help with only what you allow.

**[Try the demo](#try-the-demo)** · [Install](docs/install.md) · [Guides](#guides) · [Security](SECURITY.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/hero-dark.png">
  <img alt="Plainbook on a phone: the Home screen with safe to spend, and the plan for this paycheck" src="docs/images/hero-light.png" width="720">
</picture>

> **Early days.** Plainbook is new. Bank connections are tested against stand-ins, not live banks, so start with
> the demo, a Plaid sandbox account or a file exported from your bank.

## What it does

- **Safe to spend:** what is left until your next payday, after the bills due before it.
- **Paychecks:** every upcoming bill sits on the paycheck that pays it. Drag one to move it.
- **Bills and subscriptions:** found in your transactions and shown on a calendar, with a nudge
  before a free trial turns into a charge.
- **Spending:** by category and by month, with a monthly plan for each category.
- **Your bank, your choice:** Plaid with your own keys, SimpleFIN, or a CSV, OFX or QFX file.
- **Receipts and orders:** keep receipt photos and order exports next to the charge they belong to.
- **AI assistants on a short leash:** each one gets its own key that says what it can see and change.
- **Made for your phone:** add it to your home screen and turn on reminders.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/screens-dark.png">
  <img alt="Spending by month, transactions by day, and the bill calendar" src="docs/images/screens-light.png">
</picture>

## Try the demo

Made-up data, no bank and no keys. You need Rust 1.99.1 or newer. In a copy of this repository:

```sh
cargo install --path rust/crates/server --bin moneyhub --locked --features workers/bundled
MONEYHUB_DATA_DIR="$PWD/data" moneyhub demo
```

Open http://127.0.0.1:8151 and sign in with the PIN `demo`.

Or with Docker: `docker compose --profile demo up --build demo`, then open http://127.0.0.1:8152
(PIN `demo`).

## Install

With Docker, in a copy of this repository:

```sh
mkdir -p secrets && chmod 700 secrets
printf '%s' 'pick-a-long-passphrase' > secrets/moneyhub_password
chmod 600 secrets/moneyhub_password
sudo chown 10001:10001 secrets/moneyhub_password
docker compose up -d --build
```

Use your own passphrase: the app refuses to start with the sample one. Open http://127.0.0.1:8151
and sign in with it. To connect a bank, reach it from your
phone, or run it without Docker, see the [install guide](docs/install.md).

## Your data stays yours

- **Where it lives:** one folder on your machine. There is no Plainbook account or server.
- **What leaves it:** only what you turn on: bank sync, reminders and store logos.
- **Bank keys:** held by a separate background worker. The web app can't read them and refuses to
  start if it is given them.
- **AI:** none built in. Your own assistants get in only with a key you create.
- **Backups:** one file a day under Docker, keeping the last 7 days and 4 weeks. A restore checks
  every file before it writes. Backups are not encrypted.

## AI assistants

Give an assistant its own key from **More › AI assistants** (or `/agents`). Pick **Read only**,
**Can sort and add notes**, or choose each permission, and when the key stops working. The page then
shows setup ready to paste into your assistant.

- Assistants can't move money: no key can pay, transfer or see your bank password.
- It sees only what the key allows. Account IDs are masked unless you allow full ones.
- It can answer "what can I spend until payday?" with the same numbers as the app.
- Every request is written to a log you can check for tampering, and every change can be undone.
- It connects over MCP (HTTP or a local program) or a plain web API.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/agents-dark.png">
  <img alt="The AI assistants page: a note that assistants can't move money, then a new key with a name and a choice of Read only, Can sort and add notes, or Custom" src="docs/images/agents-light.png" width="420">
</picture>

See [AI assistants](docs/ai-agents.md) for setup.

## Guides

| Guide | What's in it |
|---|---|
| [Install and run](docs/install.md) | Docker or not, your phone, backups and updates |
| [Your bank and your files](docs/bank-and-files.md) | Plaid, SimpleFIN, statements, receipts and orders |
| [Paychecks](docs/paychecks.md) | How safe to spend and the paycheck plan work |
| [AI assistants](docs/ai-agents.md) | Keys, what they can see, MCP and the API |
| [Reference](docs/reference.md) | Every setting and command, plus quick ones like `bal` |

## How it's built

The app is the Rust program in `rust/`: the web server, sign-in, bank sync and background workers, with
the screens in `moneyhub_oss/static` built into it. The Python package in `moneyhub_oss/` is not the app.
It is a reference copy the tests compare the Rust app against, and it hosts optional Python plugins.

## Contributing

Bug reports and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers the full test suite
and how the code fits together. Report security problems privately, as [SECURITY.md](SECURITY.md) explains.

## License

AGPL-3.0-or-later. Copyright (c) 2026 Ken Molina. See [LICENSE](LICENSE) and [THIRD_PARTY.md](THIRD_PARTY.md).

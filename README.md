<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/plainbook-lockup-on-dark.svg">
    <img alt="Plainbook" src="docs/images/plainbook-lockup.svg" height="44">
  </picture>
</h1>

**Your own money app on your own machine.**

See your spending, bills, subscriptions, plans and net worth in one private app. Your data stays on your machine. AI assistants see only what you allow.

**[Try the demo](#try-the-demo)** · [Install](#install) · [Guides](#guides) · [Security](SECURITY.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/hero-dark.png">
  <img alt="Plainbook on a phone: the Home screen with safe to spend, and the plan for this paycheck" src="docs/images/hero-light.png" width="720">
</picture>

## What it does

- **Safe to spend:** see what is left in checking until your next payday, after upcoming bills.
- **Paychecks:** see which paycheck pays each bill. Drag a bill to move it to another paycheck.
- **Bills and subscriptions:** spot recurring charges, view them on a calendar, and get a reminder before a free trial charges you.
- **Spending and plans:** track spending by category and month, set monthly category plans, and watch savings goals.
- **Net worth:** track bank accounts, credit cards, loans, investments, and manual assets or debts.
- **Bank sync or files:** connect with Plaid (using your own keys), connect with SimpleFIN, or upload CSV, OFX, or QFX files.
- **Receipts and orders:** attach receipt photos and store order exports to the matching charge.
- **AI assistants you control:** create an assistant key that sets exactly what an AI assistant can see or change.
- **On your phone:** add it to your home screen.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/screens-dark.png">
  <img alt="Spending by month, transactions by day, and the bill calendar" src="docs/images/screens-light.png">
</picture>

## Try the demo

Try Plainbook with made-up data. No bank or keys needed.

**Installed with the [one-line installer](#install)?** Run:

```sh
plainbook demo
```

Open http://127.0.0.1:8152 and sign in with PIN `demo`. The demo has its own data, deleted when you press Ctrl-C. Your own Plainbook keeps running and is not touched.

**Or with Rust** (1.99.1 or newer), in a copy of this repo:

```sh
cargo install --path rust/crates/server --locked --features workers/bundled
MONEYHUB_DATA_DIR="$PWD/data" plainbook demo
```

Open http://127.0.0.1:8151 and sign in with PIN `demo`.

**Or with Docker:**

```sh
docker compose --profile demo up --build demo
```

Open http://127.0.0.1:8152 and sign in with PIN `demo`.

## Install

One line, then open the link it prints and enter the setup code to create your password.

**Mac or Linux**, in Terminal:

```sh
curl -fsSL https://github.com/Ken-Jee/plainbook/releases/latest/download/install.sh | sh
```

**Windows**, in PowerShell (it runs Plainbook in WSL, and sets WSL up if needed):

```powershell
irm https://github.com/Ken-Jee/plainbook/releases/latest/download/install.ps1 | iex
```

**Update:** run the same line again. Your data is kept.
**Remove:** `plainbook uninstall` (your data stays; add `--delete-data` to delete it). On Windows:
`$env:PLAINBOOK_UNINSTALL=1`, then the same line.

**Already use Docker?** In an empty folder:
`curl -fsSLO https://github.com/Ken-Jee/plainbook/releases/latest/download/compose.yaml && docker compose up -d`.
Then open `http://localhost:8151` and create your password straight away. The setup code is in `docker compose logs app`.
Docker runs on UTC: the [install guide](docs/install.md#already-use-docker) has two lines that set your time zone.

New in 0.1.0. The [install guide](docs/install.md) has the details and how to install by hand.

## Your data stays yours

- **One folder on your machine.** Plainbook has no cloud account and no server of its own.
- **Nothing leaves unless you turn it on:** bank sync, phone reminders, and store logos.
- **Bank keys stay separate.** Only the sync helper uses your bank key and bank credentials; the web app refuses to start if given them. Under Docker the web app cannot read them at all. Without Docker both run as you, so your own user account is what protects them.
- **Daily backups under Docker:** one file a day, keeping the last 7 daily and 4 weekly copies. Restores check every file before writing. Backups are not encrypted.

## AI assistants

Create a key at **More › AI assistants**. Pick **Read only**, **Can sort and add notes** or **Custom**, and when it expires. No key can move money or see your bank password. Account IDs stay masked unless you allow full ones. Every call is logged and every change can be undone.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/agents-dark.png">
  <img alt="The AI assistants page: a note that assistants can't move money, then a new key with a name and a choice of Read only, Can sort and add notes, or Custom" src="docs/images/agents-light.png" width="420">
</picture>

See [AI assistants](docs/ai-agents.md) for setup steps and endpoints.

## Guides

| Guide | Covers |
|---|---|
| [Install and run](docs/install.md) | Set up, phone access, backups, updates |
| [Your bank and your files](docs/bank-and-files.md) | Connect a bank, upload files, receipts |
| [Paychecks](docs/paychecks.md) | Paydays and safe to spend |
| [Net worth and manual items](docs/manual-valuations.md) | Manual assets and debts |
| [AI assistants](docs/ai-agents.md) | Assistant keys, MCP and the web API |
| [Reference](docs/reference.md) | Every setting and command |
| [Security](SECURITY.md) | How your data is protected |
| [Native iOS companion](native/Plainbook/README.md) | Untested iOS widgets app |

## How it's built

The app is the Rust program in `rust/`. `moneyhub_oss/` is a Python test copy; don't run it as your server.

Coding agents: start with [AGENTS.md](AGENTS.md).

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) to build and run the tests. Report security issues privately using [SECURITY.md](SECURITY.md).

## License

AGPL-3.0-or-later. Copyright (c) 2026 Ken Molina. See [LICENSE](LICENSE) and [THIRD_PARTY.md](THIRD_PARTY.md).

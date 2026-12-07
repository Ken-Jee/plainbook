# Reference

Every setting and every command.

## Settings

Settings are environment variables. Under Docker, put them in `.env` next to `compose.yaml` (start
from `.env.example`). Bank keys go in `.env.sync` instead, which only the sync worker reads.

Most secret settings also have a `_FILE` form that reads the value from a file. That file must not be
readable by group or others.

### Basics

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_DATA_DIR` | `/data` | The folder for everything Plainbook keeps. Must be a full path. |
| `MONEYHUB_BIND` | `127.0.0.1` | The address it listens on. The container uses `0.0.0.0` and Docker publishes it on 127.0.0.1 only. |
| `MONEYHUB_PORT` | `8151` | The port. |
| `MONEYHUB_TODAY` | (none) | Pretend today is this `YYYY-MM-DD` date. |
| `MONEYHUB_LOG` | off | Log one line per request. |

### Signing in

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_PASSWORD` | (none) | Your password, 8 characters or more. Or use `MONEYHUB_PASSWORD_FILE`. |
| `MONEYHUB_PASSWORD_FILE` | (none) | Read the password from a file only you can read. Docker uses this. |
| `MONEYHUB_PASSWORD_HASH` | (none) | A hashed password from `moneyhub passwd-hash`. Wins over a plain password. The scrypt cost must be at least 16384 and the hash 32 bytes. |
| `MONEYHUB_PIN` | (none) | A PIN instead of a password. It needs 8 characters or more unless Plainbook listens on 127.0.0.1; a shorter one then only works from that computer (no proxy). A password is better. |
| `MONEYHUB_NO_AUTH` | off | No sign-in. Only allowed on 127.0.0.1, and then only direct requests to `localhost`, `127.0.0.1` or `[::1]` are answered (never through a proxy). |
| `MONEYHUB_ORIGINS` | (none) | Your public addresses, for proxies, e.g. `https://hub.example.com`. Once set, browsers may only reach Plainbook at these addresses or on 127.0.0.1. See [HTTPS](install.md#reach-it-from-your-phone). |
| `MONEYHUB_ORIGIN` | (none) | The one public address passkeys are tied to (with `MONEYHUB_RP_ID`, its host name). Also limits addresses like `MONEYHUB_ORIGINS`. |
| `MONEYHUB_RP_ID` | (none) | The host name passkeys belong to. Set it with `MONEYHUB_ORIGIN` to turn passkeys on. |
| `MONEYHUB_TRUSTED_PROXY` | off | Count wrong passwords by `X-Forwarded-For`. See [HTTPS](install.md#reach-it-from-your-phone). |
| `MONEYHUB_TRUSTED_PROXY_FROM` | `127.0.0.1/32,::1/128` | Which addresses may send that header. |

### Your bank (in `.env.sync`)

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_BANK_SOURCE` | (none) | `plaid`, `simplefin`, `file` or `demo`. |
| `MONEYHUB_BANK_KEY`, `MONEYHUB_BANK_KEY_FILE` | (none) | The key that encrypts your bank keys. Keep a copy. The file must be outside the data folder. |
| `PLAID_ENV` | `sandbox` | `sandbox` or `production`. |
| `PLAID_CLIENT_ID`, `PLAID_SECRET` | (none) | Your Plaid keys. `PLAID_SECRET_FILE` also works. |
| `PLAID_REDIRECT_URI` | (none) | An optional HTTPS address Plaid returns to. |
| `MONEYHUB_SIMPLEFIN_SETUP_TOKEN`, `MONEYHUB_SIMPLEFIN_ACCESS_URL` | (none) | A SimpleFIN setup token, or the link you already have. |
| `MONEYHUB_IMPORT_FILE`, `_FORMAT`, `_MAP`, `_ACCOUNT`, `_NAME`, `_CURRENCY`, `_PRESET` | (none) | For the `file` source: the path, format, CSV column map (JSON), account ID, bank name, currency and CSV preset. |
| `MONEYHUB_BANK_DB` | `<data>/bank.sqlite` | Where bank data is kept. The web app only reads it. |
| `MONEYHUB_LINK_HELPER` | off | `1` shows **Add a bank**. Needs `sync --watch` running; `compose.yaml` sets it. |

### Files and receipts

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_RECEIPTS` | off | Turn on receipts and photo uploads. |
| `MONEYHUB_RECEIPTS_MIN_FREE_MB` | `5120` | Refuse uploads when free disk space falls below this. |
| `MONEYHUB_INTAKE_MAX_MB` | `25` | The largest file `intake` accepts. |
| `MONEYHUB_OCR` | off | Read photos and scanned PDFs (the `ocr` profile sets it). |
| `MONEYHUB_RECEIPT_GRAMMAR` | `v1` | `v2` turns on the [more detailed receipt reader](bank-and-files.md#a-more-detailed-receipt-reader). |
| `MONEYHUB_RECEIPT_PACKS` | (none) | The folder of store files (`*.json`) for that reader. |
| `MONEYHUB_STATEMENTS` | `<data>/bill-statements.jsonl` | Bill statements for `sync` and `import-statements`. |

### Reminders and extras

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_NOTIFIER` | `none` | `none`, `webpush` (your phone) or `webhook`. |
| `MONEYHUB_VAPID_KEY`, `MONEYHUB_PUSH_SUB` | (none) | The Web Push key and contact. Make a key with `python3 -c "from moneyhub_oss.webpush import generate_key; print(generate_key()[0])"`, set it, then run `moneyhub push-key --write-public`. |
| `MONEYHUB_NOTIFY_WEBHOOK_URL` | (none) | Where `webhook` reminders go. |
| `MONEYHUB_APP_URL` | (none) | Your public app address, for links in reminders. |
| `MONEYHUB_LOGOS` | off | Allow `moneyhub logos-fetch` to download store logos. It contacts each merchant's website, and guesses `<merchant>.com` when no site is known, so those sites (and anyone watching your network) can see which merchants you use. Only public addresses are contacted. |
| `MONEYHUB_PLUGINS` | (none) | Python plugin modules to load, comma-separated. Plugins are fully trusted code. Requires the [optional host](install.md#optional-python-plugins). |
| `MONEYHUB_PLUGIN_PYTHON` | `python3` | Python executable for the optional plugin host. Unused when no plugins are enabled. |

### AI assistants

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_AGENT_RATE` | `60` | Calls a minute allowed per key. |
| `MONEYHUB_AGENT_AUDIT_DAYS` | `365` | Days to keep log lines; `0` keeps them forever. |
| `MONEYHUB_AGENT_TOKEN`, `MONEYHUB_AGENT_TOKEN_FILE` | (none) | The key `moneyhub mcp --stdio` uses. |

`<data>` means `MONEYHUB_DATA_DIR`.

## Command line

After the native install command in [Install and run](install.md#without-docker), you have a `moneyhub` command. Run it with the same settings as the app (at least `MONEYHUB_DATA_DIR`).

### Quick answers

Short commands for a quick look from your terminal. Here with the demo data, which lives in `<data>/demo`
(`MONEYHUB_DATA_DIR="$PWD/data/demo" bal`):

```console
$ bal
ACCOUNT            TYPE                   BALANCE  AVAILABLE
Signature Visa     credit/credit card   $2,310.42  $2,628.40
Basic Checking     depository/checking  $2,246.21  $2,222.81
Rainy Day Savings  depository/savings     $850.00    $850.00
Net worth $785.79
```

| Command | Shows |
|---|---|
| `bal` | Balances for each account, then net worth |
| `spent [week\|month\|YYYY-MM]` | Spending by category |
| `cats [month\|YYYY-MM]` | Spending by category, with the full category path |
| `due [days]` | Bills due in the next 14 days (or 0 to 365) |
| `subs` | Subscriptions, with what each costs a year |
| `txn <search> [--limit N]` | Matching transactions, newest first |
| `trial` | Free trials about to turn into charges |

Each takes `--json`. They're also `moneyhub short <command>`, and `moneyhub aliases` prints shell
aliases for them.

### Everyday

| Command | What it does |
|---|---|
| `serve [--bind ADDR] [--port N]` | Run the web app |
| `demo [--bind ADDR] [--port N]` | Build the made-up demo data and run the app on it |
| `folders [--json]` | Your folders with this month's spending |
| `spend --folder NAME`, `--category ID` or `--all`, with `--period P` | Spending for one folder, one category or everything |
| `subs-list [--json]` | Every subscription and bill the app knows |
| `entry-add --text "..."` | Record a cash payment from a sentence, like `"lunch $12.50 cash"` |

**Periods:** `this-month`, `last-month`, `this-quarter`, `last-quarter`, `ytd`, `last-year`,
`last-90d` (any number of days), `YYYY-MM`, `YYYY-Qn` or `YYYY-MM-DD:YYYY-MM-DD`.

### Your bank

| Command | What it does |
|---|---|
| `sync` | Sync your bank once |
| `sync --watch` | Keep syncing: every 30 minutes (4 hours for SimpleFIN), and when asked |
| `link [--watch] [--page] [--lan]` | Finish connecting a bank; `--page` serves Plaid's window on 127.0.0.1 (`--lan` allows a private-network `--bind`; the page is plain HTTP) |
| `bank-key --out FILE` | Make a new bank key in a private file outside the data folder (never overwrites) |
| `bank-token --item ID` | Save a Plaid access token read from stdin (`--env`, `--institution-name`) |
| `plaid-cost --plan trial\|paid --items-used N` | Note your Plaid plan and how many connections you've used (`--show`, `--clear`) |
| `check` | Where the bank data is, and how much is in it |
| `reconcile` | Check that the numbers add up |

### Adding data

| Command | What it does |
|---|---|
| `intake FILE...` | Add files; see [Add files](bank-and-files.md#add-files) |
| `import-file PATH` | Import one CSV, OFX or QFX statement (`--format`, `--map`, `--account`, `--name`, `--currency`) |
| `import-statements [PATH] [--dry-run]` | Import bill statements from a JSONL file (yours, private, up to 5 MB) |
| `bills-import FILE` | Import bills from a text file, one per line: `day \| name \| amount` (like `1 \| Rent \| $1,550`) |
| `paydays weekly\|biweekly\|monthly ANCHOR` | Set your paydays from one known payday |
| `export-staged DIR`, `import-staged DIR` | Copy your categories, stores, bills and paydays to another copy of Plainbook |
| `fixture PATH [--as-of DATE] [--seed N]` | Write a made-up bank file, for testing |

A CSV column map for `import-file --map` is JSON with any of `date`, `amount`, `description`, `id`,
`account`, `date_format` and `outflow`:

```sh
moneyhub import-file statement.csv --account checking --map \
  '{"date": "Date", "amount": "Amount", "description": "Description",
    "date_format": "%m/%d/%Y"}'
```

### Suggestions and reminders

| Command | What it does |
|---|---|
| `subs-suggest`, `trials-suggest` | Find likely subscriptions and free trials; you confirm them in the app |
| `trial-push` | Remind you 7 days and 1 day before a confirmed free trial turns into a charge |
| `push-key --write-public`, `push-run [--queue\|--deliver]` | Set up and send phone reminders |
| `classify` | Sum up your stores, as counts only |
| `logos-fetch [--max N] [--retry] [--dry-run]` | Download store logos (needs `MONEYHUB_LOGOS=1`) |

`subs-suggest`, `trials-suggest` and `trial-push` take `--dry-run`.

### Receipts

`receipts-categorize`, `receipts-match` and `receipts-reconcile --counts` sort, match and check
receipts. The background job runs them only when `MONEYHUB_RECEIPTS=1`.

### Running it

| Command | What it does |
|---|---|
| `migrate [--status\|--baseline\|--target N]` | Upgrade the database, see what's waiting, mark an old one, or stop at a version |
| `backup [--out PATH] [--no-files]` | Make a backup |
| `restore FILE [--force] [--dry-run]` | Check and restore a backup |
| `schedule [--once\|--dry-run] [--jobs LIST] [--interval N]` | Run the background jobs on a timer |
| `passwd-hash` | Hash a password read from stdin |
| `sessions revoke-all` | End every sign-in; every browser and device signs in again |
| `mcp --stdio` | Serve the [assistant tools](ai-agents.md) over MCP |

### Exit codes

`0` worked, `1` failed, `2` the input was refused, `3` a name matched nothing or more than one thing
(or, for the quick commands, there is no data yet or it isn't set up: run `moneyhub migrate`, then open the
app or run `moneyhub folders` once).

See [manual valuations](manual-valuations.md) for assets, debts and saved values.

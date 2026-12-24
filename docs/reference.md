# Reference

Every environment setting, command, and helper API in Plainbook.

## Settings

Plainbook is configured with environment variables. Their names start with `MONEYHUB_`, from the program's old name, and keep that prefix. Under Docker, put app settings in `.env` (start from `.env.example`) and bank keys in `.env.sync` (read only by the sync helper).

Most secret settings also accept a `<NAME>_FILE` form that reads the value from a private file (`chmod 600` — not readable by group or others). `<data>` below means your `MONEYHUB_DATA_DIR` data folder.

### Basics

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_DATA_DIR` | `/data` | Folder where Plainbook stores all data. Must be a full (absolute) path. |
| `MONEYHUB_BIND` | `127.0.0.1` | Address the web app listens on. Inside Docker it uses `0.0.0.0` and Compose publishes it on `127.0.0.1` only. |
| `MONEYHUB_PORT` | `8151` | Port the web app listens on. |
| `MONEYHUB_TODAY` | (none) | Override today's date (`YYYY-MM-DD`), mainly for demos and tests. |
| `MONEYHUB_LOG` | off | Log one line per HTTP request (without query strings or headers). |

### Sign-in

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_PASSWORD` | (none) | Your password (8+ characters). Optional: if unset, you create one in the app using the one-time setup code printed at start. If set here, it always overrides an app-created password. |
| `MONEYHUB_PASSWORD_FILE` | (none) | Read the password from a private file (an empty file counts as unset). |
| `MONEYHUB_PASSWORD_HASH` | (none) | Hashed password from `plainbook passwd-hash`. Overrides `MONEYHUB_PASSWORD`. Must use scrypt cost ≥ 16384 and a 32-byte hash. |
| `MONEYHUB_PIN` | (none) | Sign-in PIN instead of a password. Must be 8+ characters unless listening on `127.0.0.1` (a shorter PIN only answers direct local requests, never through a proxy). A password is recommended. |
| `MONEYHUB_NO_AUTH` | off | Turn sign-in off. Only allowed on `127.0.0.1`, answering direct local requests to `localhost`, `127.0.0.1`, or `[::1]` only (never behind a proxy). |
| `MONEYHUB_ORIGINS` | (none) | Comma-separated public addresses for proxies, e.g. `https://hub.example.com`. Once set, browsers can only open Plainbook at these addresses or `127.0.0.1`. See [Reach it from your phone](install.md#reach-it-from-your-phone). |
| `MONEYHUB_ORIGIN` | (none) | Single public address for passkeys (paired with `MONEYHUB_RP_ID`). Also restricts browser host names like `MONEYHUB_ORIGINS`. |
| `MONEYHUB_RP_ID` | (none) | Domain name for passkeys. Set with `MONEYHUB_ORIGIN` to enable passkeys. |
| `MONEYHUB_TRUSTED_PROXY` | off | Count wrong passwords using the proxy's `X-Forwarded-For` header. See [Wrong-password lockouts behind a proxy](install.md#wrong-password-lockouts-behind-a-proxy). |
| `MONEYHUB_TRUSTED_PROXY_FROM` | `127.0.0.1/32,::1/128` | Proxy IP addresses allowed to send `X-Forwarded-For`. |

### Your bank (sync helper only — `.env.sync`)

Never give these to the web app (`plainbook serve` refuses to start with bank credentials in its environment).

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_BANK_SOURCE` | (none) | `plaid`, `simplefin`, `file`, or `demo`. Sources configured in the app sync too. |
| `MONEYHUB_BANK_KEY` | (none) | The bank key that encrypts your saved bank tokens and keys. Keep a copy. |
| `MONEYHUB_BANK_KEY_FILE` | `~/.config/plainbook/bank.key` | File holding the bank key (must be outside `<data>`). Created on first start of `sync --watch` if unset; Compose puts it on the `bank-key` volume mounted only by `sync`. |
| `PLAID_ENV` | `sandbox` | `sandbox` (test) or `production` (real banks). |
| `PLAID_CLIENT_ID`, `PLAID_SECRET` | (none) | Your Plaid keys (`PLAID_SECRET_FILE` also works). |
| `PLAID_REDIRECT_URI` | (none) | Optional `https://` return URL for Plaid. |
| `MONEYHUB_SIMPLEFIN_SETUP_TOKEN`, `MONEYHUB_SIMPLEFIN_ACCESS_URL` | (none) | One-time SimpleFIN setup token, or an existing long-lived SimpleFIN link. |
| `MONEYHUB_IMPORT_FILE`, `_FORMAT`, `_MAP`, `_ACCOUNT`, `_NAME`, `_CURRENCY`, `_PRESET` | (none) | Settings for the `file` bank source: path, format, JSON column map, account ID, bank name, currency, and CSV preset. |
| `MONEYHUB_BANK_DB` | `<data>/bank.sqlite` | Path to the bank database (opened read-only by the web app). |
| `MONEYHUB_HELPER_DIR` | `~/.config/plainbook/helper` | Shared folder where the sync helper writes its heartbeat and public key (`helper.json`). Must be outside `<data>`, readable by the web app, writable only by the sync helper. |
| `MONEYHUB_SYNC_STATE_DIR` | `~/.config/plainbook` | Sync helper's private state folder (tracks app-configured sources and recovery code proof). Sync helper only, outside `<data>`. |
| `MONEYHUB_LINK_HELPER` | off | Deprecated. Plainbook now detects the sync helper from `helper.json`; `1` still enables **Add a bank** when no heartbeat file exists. |

### Files and receipts

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_RECEIPTS` | on | Turn receipt uploads on or off (`0` turns them off). |
| `MONEYHUB_RECEIPTS_MIN_FREE_MB` | `5120` | Refuse receipt uploads when free disk space drops below this (MB). |
| `MONEYHUB_INTAKE_MAX_MB` | `25` | Max file size (MB) accepted by `intake` and **Upload a bank file**. |
| `MONEYHUB_OCR` | off | Read receipt photos and scanned PDFs (enabled by the `ocr` Docker profile). |
| `MONEYHUB_RECEIPT_GRAMMAR` | `v1` | Set `v2` to enable the [detailed receipt reader](bank-and-files.md#a-more-detailed-receipt-reader). |
| `MONEYHUB_RECEIPT_PACKS` | (none) | Folder of custom store rule files (`*.json`) for the `v2` receipt reader. |
| `MONEYHUB_STATEMENTS` | `<data>/bill-statements.jsonl` | Bill statements JSONL path for `sync` and `import-statements`. |

### Reminders and extras

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_NOTIFIER` | `none` | `none`, `webpush` (phone alerts), or `webhook`. |
| `MONEYHUB_VAPID_KEY`, `MONEYHUB_PUSH_SUB` | (none) | Web Push private key, made by `plainbook push-key --generate` (see [Turn on phone alerts](install.md#turn-on-phone-alerts)), and your contact for the push service, like `mailto:you@example.com`. |
| `MONEYHUB_NOTIFY_WEBHOOK_URL` | (none) | HTTPS URL that receives `webhook` reminders. |
| `MONEYHUB_APP_URL` | (none) | Your public Plainbook URL for links inside reminders. |
| `MONEYHUB_LOGOS` | off | Allow `plainbook logos-fetch` to download store logos from public merchant websites (guesses `<merchant>.com` when unknown, which reveals which merchants you use to those sites and network observers). |
| `MONEYHUB_PLUGINS` | (none) | Comma-separated Python plugin modules to load. Plugins are fully trusted code; see [Install and run](install.md#optional-python-plugins). |
| `MONEYHUB_PLUGIN_PYTHON` | `python3` | Python executable for optional plugins (ignored when `MONEYHUB_PLUGINS` is unset). |

### AI assistants

| Setting | Default | What it does |
|---|---|---|
| `MONEYHUB_AGENT_RATE` | `60` | Max API/MCP calls per minute per assistant key. |
| `MONEYHUB_AGENT_AUDIT_DAYS` | `365` | Days to keep assistant activity log entries (`0` keeps them forever). |
| `MONEYHUB_AGENT_TOKEN`, `MONEYHUB_AGENT_TOKEN_FILE` | (none) | Assistant key used by `plainbook mcp --stdio`. |

## Command line

Once Plainbook is installed (see [Install and run](install.md)), run `plainbook` with the same settings as the server (at least `MONEYHUB_DATA_DIR`). The old name, `moneyhub`, still works too, so older scripts keep running.

### Quick terminal commands

Fast read-only lookups from your terminal. Example with the demo (`MONEYHUB_DATA_DIR="$PWD/data/demo" bal`):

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
| `bal` | Account balances and net worth |
| `spent [week\|month\|YYYY-MM]` | Spending by category |
| `cats [month\|YYYY-MM]` | Spending by full category path |
| `due [days]` | Bills due in the next 14 days (or `0`–`365`) |
| `subs` | Subscriptions with yearly totals |
| `txn <search> [--limit N]` | Matching transactions, newest first |
| `trial` | Free trials about to charge |

Every quick command accepts `--json`. Run them as `plainbook short <command>`, or run `plainbook aliases` to print shell aliases.

### Everyday commands

| Command | What it does |
|---|---|
| `serve [--bind ADDR] [--port N]` | Run the web app |
| `demo [--bind ADDR] [--port N]` | Build made-up demo data in `<data>/demo` and start the app on it. From the installer's `plainbook` command it runs apart from your install instead: port 8152, a throwaway folder, none of your settings |
| `folders [--json]` | List folders with this month's spending |
| `spend --folder NAME \| --category ID \| --all --period P` | Show spending for one folder, category, or everything |
| `subs-list [--json]` | List all known bills and subscriptions |
| `entry-add --text "..."` | Add a cash expense in US dollars from plain words, e.g. `"lunch $12.50 cash"` |

**Periods (`--period`):** `this-month`, `last-month`, `this-quarter`, `last-quarter`, `ytd`, `last-year`, `last-90d` (any number of days), `YYYY-MM`, `YYYY-Qn`, or `YYYY-MM-DD:YYYY-MM-DD`.

### Bank and sync commands

| Command | What it does |
|---|---|
| `sync` | Run one bank sync and exit |
| `sync --watch` | Run the sync helper: syncs every 30 min (4 hr for SimpleFIN), handles app resyncs, Plaid links, and key setup |
| `link [--watch] [--page] [--lan]` | Finish a Plaid link request; `--page` serves Plaid's window on `127.0.0.1` (`--lan` allows a private LAN `--bind` over plain HTTP) |
| `bank-key --out FILE` | Create a new private bank key file outside `<data>` (never overwrites) |
| `bank-key --show` | Print the sync helper's bank key and fingerprint (run where the sync helper runs) |
| `bank-settings --forget NAME` | Clear app-saved `simplefin` or `plaid` keys if you lost the current ones |
| `bank-token --item ID` | Save a Plaid access token from stdin (`--env`, `--institution-name`) |
| `plaid-cost --plan PLAN [--items-used N]` | Record your Plaid plan (`trial`, `pay-as-you-go`, `growth`, `custom`, `unknown`, or `paid`); `--items-used` is needed for `trial`. Also `--show`, `--clear` |
| `check` | Show bank database path and row counts |
| `reconcile` | Check that all totals match |

### Adding data

| Command | What it does |
|---|---|
| `intake FILE...` | Import bank files, orders, receipts, bills, or zips (see [Add files](bank-and-files.md#add-files)) |
| `import-file PATH` | Import one CSV, OFX, or QFX statement (`--format`, `--map`, `--preset`, `--account`, `--name`, `--currency`) |
| `import-statements [PATH] [--dry-run]` | Import bill statements from a private JSONL file (up to 5 MB) |
| `bills-import FILE` | Import bills from text lines formatted `day \| name \| amount` (e.g. `1 \| Rent \| $1,550`) |
| `paydays weekly\|biweekly\|monthly ANCHOR` | Set paydays starting from one known date |
| `export-staged DIR`, `import-staged DIR` | Copy categories, merchant rules, bills, and paydays to another Plainbook install |
| `fixture PATH [--as-of DATE] [--seed N]` | Generate a made-up bank file for testing |

Example custom CSV column map (`date`, `amount`, `description`, `id`, `account`, `date_format`, `outflow`):

```sh
plainbook import-file statement.csv --account checking --map \
  '{"date": "Date", "amount": "Amount", "description": "Description",
    "date_format": "%m/%d/%Y"}'
```

### Suggestions, reminders, and receipts

| Command | What it does |
|---|---|
| `subs-suggest`, `trials-suggest` | Find likely subscriptions and free trials for you to confirm in the app (accepts `--dry-run`) |
| `trial-push` | Send reminders 7 days and 1 day before a confirmed free trial charges (accepts `--dry-run`) |
| `push-key --generate` | Make the key for phone alerts and print its settings lines |
| `push-key --write-public` | Publish the public half of a key you set yourself |
| `push-run [--queue\|--deliver]` | Send phone reminders |
| `classify` | Summarize merchant profiles (counts only) |
| `logos-fetch [--max N] [--retry] [--dry-run]` | Download store logos (requires `MONEYHUB_LOGOS=1`) |
| `receipts-categorize`, `receipts-match`, `receipts-reconcile --counts` | Sort, match, and verify receipts (run automatically by background jobs unless `MONEYHUB_RECEIPTS=0`) |

### Server and maintenance commands

| Command | What it does |
|---|---|
| `migrate [--status\|--baseline\|--target N]` | Upgrade the database, check status, stamp an old DB, or stop at version `N` |
| `backup [--out PATH] [--no-files]` | Create a backup archive |
| `restore FILE [--force] [--reset-access] [--dry-run]` | Check and restore a backup |
| `schedule [--once\|--dry-run] [--jobs LIST] [--interval N]` | Run background jobs on a schedule |
| `passwd-hash` | Hash a password read from stdin |
| `setup-code` | Print a new one-time setup code (only before any password exists) |
| `sessions revoke-all` | Sign out every browser and device |
| `mcp --stdio` | Serve [AI assistant tools](ai-agents.md) over stdio MCP |

### Exit codes

- `0` — succeeded
- `1` — failed
- `2` — invalid input
- `3` — name matched zero or multiple items (or, for quick commands, no data initialized yet — run `plainbook migrate` and open the app or run `plainbook folders` once)

## Advanced HTTP endpoints

### Upload a bank file over HTTP

**Upload a bank file** sends raw file bytes to `POST /api/files/upload?name=FILE` (requires sign-in, same-origin check, and request token). `name` must end in `.csv`, `.ofx`, or `.qfx` (OFX/QFX files must contain `OFX` near the start). For CSV, add `&account=NICKNAME` with a unique name for this account (up to 80 characters). Reuse it for later statements from that account. OFX and QFX use the nickname only when the file has no account ID. Add `&preset=NAME` to specify a [CSV layout](bank-and-files.md#bank-statements). Returns `201` with `id`; background jobs import it within seconds.

Poll `GET /api/files/upload?id=ID` until `"state": "done"` (results are kept for 24 hours):

| Field | Meaning |
|---|---|
| `status` | `loaded`, `duplicate` (already imported), or `failed` |
| `added` / `modified` / `skipped` | New, updated and unchanged transactions |
| `accounts` | Accounts in a loaded statement, even if only the balance changed |
| `error` | Plain-English reason on failure |
| `presets` | Suggested CSV layouts if column auto-detection failed |

Error codes: `401` (not signed in), `403` (cross-site or missing request token), `415` (wrong file type), `413` (over `MONEYHUB_INTAKE_MAX_MB`), `400` (empty file, invalid account nickname or unknown preset).

### Send bank keys over HTTP

The Connections screen sends bank keys to `POST /api/connections/setup` (signed in, same-origin, with request token) as `{"source": "simplefin" | "plaid", "sealed": {...}}`. The browser seals a JSON object containing the keys plus a one-time `nonce` from `GET /api/connections` (`helper.nonce`) to `helper.public_key` using ECDH P-256 + HKDF-SHA256 + AES-256-GCM (see `moneyhub_oss/static/seal.js`). The web server checks shape and size only and writes `link/setup-<id>.json` for the sync helper. On plain `http://`, the browser may send `"plain": {...}` so the server seals it on arrival without saving a copy. Up to 8 requests may wait at once (`429` above that).

| `source` | Fields |
|---|---|
| `simplefin` | `setup_token` |
| `plaid` | `client_id`, `secret`, `env` (`sandbox` or `production`), optional `redirect_uri` |

Replacing saved keys also requires `current` (the current setup token or Plaid secret). Returns `202` with `id`; `GET /api/connections/setup?id=ID` returns `"waiting"`, `"done"`, or `"failed"` with `error` (done/failed results are returned once). Error codes: `401`, `403`, `400`, `413` (>4 KB), `409` (set by server settings), `429` (queue full), `503` (sync helper not running).

`POST /api/connections/bank-key` with `{"fingerprint": "..."}` marks that bank key fingerprint as backed up so the prompt disappears.

See [Net worth and manual items](manual-valuations.md) for manual assets, manual debts, and saved net worth snapshots.

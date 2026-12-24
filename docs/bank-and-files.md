# Your bank and your files

Bring your transactions into Plainbook by connecting a bank or uploading files.

## Connect a bank

Pick one method, or mix them:

| Method | Best for |
|---|---|
| [Plaid](#plaid) | Many banks. Uses your own Plaid developer account and keys. |
| [SimpleFIN](#simplefin) | A bridge service where one setup token covers your banks (up to 2 years of history). |
| [A file from your bank](#a-file-from-your-bank) | Any bank that exports CSV, OFX, or QFX. No third-party account needed. |

Plaid and SimpleFIN are paid services run by other companies, not by Plainbook.

### Plaid

1. Create a Plaid developer account and copy your **Client ID** and **Secret**.
2. In Plainbook, open **More › Connections** and tap **Connect with Plaid** (or **Add a bank**).
3. Enter your Client ID, Secret, and choose **Sandbox** (test banks) or **Production** (real banks).
   - Plainbook fills in your redirect address (`<your address>/connect`). Add it to your Plaid dashboard's allowed redirect URIs, or leave it blank. Plaid only accepts `https://` redirect addresses.
4. Choose **Add a bank**.
5. Choose your Plaid plan (shown on your Plaid dashboard).
   - On **Trial**, enter how many banks you have already connected on that Plaid account.
   - Choose **Not sure** if you don't know (Plainbook still lets you add a bank, but cannot estimate Plaid's cost).
6. Review what Plaid may charge for one more bank, check the box, and tap **Continue to Plaid**. Finish signing in inside Plaid's window, and the sync helper will save the connection and sync your transactions.

You can change your Plaid plan (**Change plan**) or Plaid keys (**Change Plaid keys**) from the same screen later.

#### Set Plaid keys in `.env.sync` instead

Keys in the sync helper's settings (`.env.sync` under Docker, or its environment) always override keys entered in the app:

```sh
touch .env.sync && chmod 600 .env.sync
cat > .env.sync <<'EOF'
MONEYHUB_BANK_SOURCE=plaid
PLAID_ENV=sandbox
PLAID_CLIENT_ID=your-client-id
PLAID_SECRET=your-secret
EOF
```

Change `PLAID_ENV` to `production` when you are ready for real banks.

#### Already have a Plaid access token?

Add it from the command line without opening Plaid's window. The token is read from stdin and never echoed:

```sh
printf '%s\n' "$PLAID_ACCESS_TOKEN" | plainbook bank-token \
  --item item_existing --env sandbox --institution-name "My bank"
```

### SimpleFIN

SimpleFIN Bridge is a paid third-party service. Create an account there, link your banks, and copy a **setup token**.

1. In Plainbook, open **More › Connections** and tap **Connect with SimpleFIN**.
2. Paste your setup token and tap **Connect**.

The sync helper exchanges the one-time setup token for a long-lived link, saves it encrypted, and syncs right away. To change accounts later, create a new setup token and enter it along with your current one.

#### Set SimpleFIN in `.env.sync` instead

Settings in `.env.sync` always override the app:

```sh
MONEYHUB_BANK_SOURCE=simplefin
MONEYHUB_SIMPLEFIN_SETUP_TOKEN=the-setup-token
```

If you already have a long-lived SimpleFIN access URL, set `MONEYHUB_SIMPLEFIN_ACCESS_URL` instead.

SimpleFIN allows 24 requests a day. Plainbook syncs every 4 hours, checks the last 7 days for late changes and never sends more than 24 in a day. When they are used up, it waits and says so. SimpleFIN wants no more than 45 days in one request, so Plainbook asks for 44 days at a time: the first sync brings about 13 months, newest first, and the next few syncs bring the rest of the two years. When a pending charge posts, your note, category, split and folder move to the posted charge if the account, shop and amount match. If two charges fit equally well, they stay where they were. If one bank needs you to sign in again, the others still sync, and **Settings › Sync and checks** shows the bank's message.

SimpleFIN links must use `https://` and point to a public internet address — local network, loopback, and link-local addresses are refused (plain `http://` is only allowed to `127.0.0.1` for test servers). Responses over 10 MB are refused.

### A file from your bank

Download a CSV, OFX, or QFX file from your bank's website (usually under **Statements** or **Export**). OFX and QFX work best.

Plainbook shows totals in US dollars. It saves accounts in other currencies but leaves their balances and transactions out of dollar totals and forecasts. Check **Net worth** to see which accounts it left out. It also leaves out accounts with missing or conflicting currency records.

Plainbook reads the currency from OFX or QFX and checks any currency you supply against the file. If the file lacks a currency code, use `--currency` with `plainbook intake`. CSV files without a currency column default to USD unless you give a different code.

In Plainbook, open **More › Connections** and tap **Upload a bank file**. Or run from the command line:

```sh
plainbook intake statement.csv --preset signed-amount --account checking
```

CSV column layouts vary by bank. A **preset** is a saved CSV column layout — see [Bank statements](#bank-statements) below.

### How often it syncs

The sync helper syncs Plaid every 30 minutes and SimpleFIN every 4 hours, plus right away when you tap **Resync now** (in **Settings › Sync and checks**) or add a bank. Sources set in `.env.sync` and sources set in the app all sync together.

### Without Docker

Run the sync helper as its own process in a separate shell (see [Install and run](install.md)):

```sh
export MONEYHUB_DATA_DIR="$PWD/data"
plainbook sync --watch
```

On first start, it creates your bank key at `~/.config/plainbook/bank.key` (or set `MONEYHUB_BANK_KEY_FILE` to another path outside your data folder). Then enter SimpleFIN or Plaid keys in the app, or set them in the sync helper's shell:

```sh
export MONEYHUB_BANK_SOURCE=plaid PLAID_ENV=sandbox PLAID_CLIENT_ID=... PLAID_SECRET=...
plainbook sync --watch
```

Never export bank keys in the shell where you run `plainbook serve` — the web app refuses to start if they are present.

Useful commands:

- `plainbook sync` — run one sync and exit (handy for testing a connection).
- `plainbook bank-key --out FILE` — create a new private bank key file outside the data folder (never overwrites an existing file).
- `plainbook link --page` — serve Plaid's link window locally on `127.0.0.1` over plain HTTP. Adding `--lan --bind <your private LAN IP>` lets another device on your network open it, but the link tokens travel unencrypted over your LAN (behind a long random URL).

### How your bank keys are kept

Only the **sync helper** (`sync` service / `plainbook sync --watch`) talks to your bank. It encrypts all bank tokens and keys using one master key called the **bank key**. The web app opens your bank data read-only and cannot read your bank keys (note: `bank.sqlite` sits on a shared volume every container can write — see [Known limits](../SECURITY.md#known-limits)).

- **Where the bank key lives:** the sync helper creates it on first start if you do not supply one. Under Docker it lives in the `bank-key` volume (mounted only by `sync`); without Docker it lives in `~/.config/plainbook/bank.key`. You can supply your own via `MONEYHUB_BANK_KEY` or `MONEYHUB_BANK_KEY_FILE` in the sync helper's settings.
- **Keep the bank key in a Docker secret instead:**
  ```sh
  python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" \
    > secrets/moneyhub_bank_key
  chmod 600 secrets/moneyhub_bank_key
  sudo chown 10001:10001 secrets/moneyhub_bank_key
  touch .env && chmod 600 .env
  echo 'COMPOSE_FILE=compose.yaml:compose.bank-key.yaml' >> .env
  ```
  `compose.bank-key.yaml` mounts it as `MONEYHUB_BANK_KEY_FILE` into `sync` only; no other container can read it.
- **Keys typed in the app:** your browser locks SimpleFIN and Plaid keys with the sync helper's public key before sending them. The web server only passes the locked data along — it cannot open it and never saves it. The sync helper opens, checks, and stores the keys in `bank.sqlite`, encrypted with your bank key. This relies on the public key belonging to the sync helper: under Docker only `sync` can write it; without Docker any program running as your user could replace it (see [Known limits](../SECURITY.md#known-limits)).
- **HTTPS vs plain HTTP:** browsers only lock keys on HTTPS or `localhost`. On plain `http://` on your local network, Plainbook asks first: you can either send keys to your server (which locks them on arrival and keeps no copy, so they pass through server memory once) or set them from the command line.
- **Replacing saved keys:** requires your current setup token or Plaid secret, so someone in a signed-in browser cannot quietly swap in their own Plaid account. This does **not** protect a source you have not set up yet. Lost your current keys? Clear them on the server and set them up again:
  ```sh
  docker compose exec sync plainbook bank-settings --forget simplefin   # or plaid (Docker)
  plainbook bank-settings --forget simplefin                            # without Docker, as the sync helper's user
  ```
- **Server settings always win:** when keys are set in `.env.sync` or the sync helper's environment, the app shows **Set by server settings** and will not let you change them in the browser.

This isolation is enforced in code:

- `plainbook serve` refuses to start if `MONEYHUB_BANK_KEY`, `PLAID_CLIENT_ID`, `PLAID_SECRET`, `MONEYHUB_SIMPLEFIN_ACCESS_URL`, or `MONEYHUB_SIMPLEFIN_SETUP_TOKEN` (or any `_FILE` form) is in its environment.
- The web app's read-only view of `bank.sqlite` blocks reading encrypted bank tokens and saved bank keys.
- The bank key file must live outside the data folder (symlinks are followed), since the web app, background jobs, and photo reader share the data folder.
- Plugins and the photo reader start with a cleared environment, and plugins never load in a process that holds bank keys.

#### Save a copy of your bank key

If you lose the bank key, your saved bank connections cannot be opened and you must reconnect your banks. **Connections** prompts you to save a copy.

**Option 1: Save a recovery code (easiest)**

1. Tap **Save a copy of your bank key**, then **Get a recovery code**.
2. Copy the 28-character **recovery code** into your password manager (such as Apple Passwords, Bitwarden, or 1Password). Also save the **bank key fingerprint** shown on screen so you can verify your key after a reinstall.
3. Check **I saved this code**.
4. For your first recovery code, enter the one-time **pairing code** printed in the sync helper's log (this proves you have server access; each pairing code works once for 15 minutes, and a new one prints when it expires):
   ```sh
   docker compose logs sync | grep "pairing code" | tail -1     # Docker; without Docker, check the sync helper's output
   ```
5. Tap **Save this code**.

Replacing a recovery code requires your current recovery code (or the pairing code if you lost it). **Important:** making a new recovery code does **not** make the old one useless — the old code still opens older backups. If a recovery code leaks, create a brand-new bank key.

Your browser locks the recovery code to the sync helper before sending it (HTTPS or `localhost` required), and the sync helper stores only an encrypted copy of the bank key in `bank.sqlite`. **Warning:** a compromised web server can see any recovery code or pairing code this page displays or accepts; with either code it can open the bank key (since it already has `bank.sqlite`) and can replace your recovery code with its own. See [SECURITY.md](../SECURITY.md#copies-of-the-bank-key).

**Option 2: Copy the bank key file on your server**

Run the command shown under **Or copy the key on your server**:

```sh
docker compose exec sync plainbook bank-key --show    # Docker
plainbook bank-key --show                             # without Docker, as the sync helper's user
```

It prints the bank key and its short fingerprint (matching the app). **Keep this copy separate from your backups:** anyone with both a backup and your bank key can open your bank connections.

#### Bring back your bank key

If you reinstall and keep your data folder but lose the bank key (the `bank-key` volume or `~/.config/plainbook`), the sync helper pauses instead of overwriting anything, and **Connections** shows **Bring back your bank key**.

1. Tap **Bring back your bank key**, paste your **recovery code**, and tap **Bring it back**.
2. If the sync helper's own state folder was lost too (under Docker it shares the `bank-key` volume), Plainbook also asks for the **pairing code** from the sync helper's log.
3. Check that the restored **fingerprint** shown in the app and the sync helper's log matches the one you saved.

Failed restore tries are limited to 5 every 15 minutes. You can also place your backed-up key file back in place and restart the sync helper.

**Lost the bank key with no copy?** Your old bank connections cannot be opened. Create a fresh bank key, clear saved app keys, and connect your banks again:

```sh
docker compose run --rm sync plainbook bank-key --out /bank-key/bank.key           # Docker
docker compose run --rm sync plainbook bank-settings --forget simplefin            # and plaid
plainbook bank-key --out ~/.config/plainbook/bank.key                              # without Docker
```

## How charges get sorted

Plainbook picks a category for each charge using the first match in this order:

1. **Your rules and edits:** a category you picked on a charge, a rule you created, or your answer for a store.
2. **Your bank's category**, when the bank gives a real one.
3. **Plainbook's built-in list**, when the bank sends "other" or nothing. It covers several hundred common US stores plus simple rules: Zelle, Venmo, and Cash App go to *Zelle, Venmo and the like*; pay-advance apps like Earnin go to *Pay advance in and out*; crypto exchanges and brokers go to *Transfers*; words like *pizza*, *sushi*, or *coffee* go to *Food out*. Money coming in is only auto-sorted into transfers. Everything runs locally — nothing leaves your machine.

Anything left over is marked **Unsorted**. When a bank sends messy text with no clean store name, the built-in list tidies it up (for example, `Pos Debit 1234 Dd *doordash Mcdon` becomes `DoorDash`).

Built-in guesses stay unconfirmed and appear under **Check these**, biggest dollar amounts first. Your answer there becomes a rule for past and future charges from that store, and neither your bank nor the built-in list will override it. To sort the rest, give an [AI assistant](ai-agents.md) a key that may write transactions. The list lives in `moneyhub_oss/builtin_sort.json`.

## Add files

Give Plainbook a file and it automatically detects whether it is a bank statement, store order export, receipt, or bill statement. Duplicate files are only stored once.

**In the app:** open **More › Connections** and tap **Upload a bank file**. Plainbook shows **Importing…**, then shows how many transactions it added, updated, or found unchanged. It also tells you when it creates an account and shows its name. If Plainbook cannot guess a CSV's columns, it lets you pick a [CSV layout](#bank-statements) and retry. (A CSV that matches none of the built-in layouts needs `plainbook import-file --map`.)

Uploaded files are saved in `<data folder>/file-uploads` and imported within seconds by the `jobs` worker (`uploads` job). If background jobs have not run in the last 90 seconds (such as in `plainbook demo` or standalone `plainbook serve`), the web app imports the file itself. Neither holds your bank keys.

**From the command line:**

```sh
plainbook intake statement.csv --preset signed-amount --account checking
```

| File you add | What Plainbook creates |
|---|---|
| Bank CSV, OFX, or QFX | Transactions |
| Store order export (Amazon, Apple, eBay, Walmart) | One receipt per order, matched to its bank charge by amount, date, and store |
| Receipt (text or photo) or bill statement (text or PDF) | Read, checked, and saved as `parsed` |
| Zip file | Each file inside it, one folder level deep |

You can upload receipt photos and PDFs right in the app (set `MONEYHUB_RECEIPTS=0` to turn receipts off).

**File safety checks:** Plainbook checks that every `.pdf`, `.jpg`, `.png`, and `.heic` file's contents match its file extension before opening it. Uploaded JPEG photos have their camera metadata (EXIF, XMP, IPTC — location, device, and time) removed while keeping orientation upright. **PNG and HEIC photos are stored as sent**, so a phone HEIC may still contain your location.

### Handy command options

| Option | What it does |
|---|---|
| `--account`, `--institution`, `--currency` | Fill in details missing from the file |
| `--preset NAME` | Choose a CSV column layout (listed below) |
| `--watch DIR` | Watch a folder and import new files every 5 seconds |
| `--retry SHA` | Retry importing a file that failed |

### Bank statements

For a CSV, enter a short account nickname like **Daily checking**. Use a different nickname for each account, even at different banks. Use the same nickname for later files from that account. Capital letters and extra spaces do not matter. Leave out account numbers. OFX and QFX usually name the account for you. Export one account at a time.

Older CSV uploads used the name `imported` by default. Use that name again only if those files all belong to this account. If files from different accounts were mixed together, compare them with your original statements before you import more.

Plainbook uses the date beside the closing balance. An older or undated balance cannot replace a newer dated one. For balances saved before Plainbook kept statement dates, it uses the day you imported the file. A statement dated before that day still adds its transactions.

Built-in CSV layouts (`--preset` names):

`signed-amount` · `debit-credit` · `card-positive` · `positional-no-header` · `quoted-withdrawal-deposit` · `iso-date-signed` · `card-clearing-date`

None of these has been verified against real bank exports yet, so each is labeled `(unverified layout)`. Presets require exact column names: if `intake` reports `failed=1`, use `plainbook import-file --map` with your own column names (see [Reference](reference.md#adding-data)).

### Order exports

The Amazon, Apple, eBay, and Walmart order layouts are made up (no real exports were available during development) and are labeled `(synthetic layout)`. Real exports with different column names will not match yet.

### Receipt photos

Plainbook reads text receipts by default. To read receipt photos and scanned PDFs, start the optional photo reader (OCR):

```sh
docker compose --profile ocr up -d
```

It watches `intake-inbox` inside your data folder. Photos it cannot read are flagged for you to enter by hand. The photo reader is new and has not been tested on real photos yet.

#### A more detailed receipt reader

Set `MONEYHUB_RECEIPT_GRAMMAR=v2` to turn on the newer receipt parser (off by default). It classifies each line (item, discount, weight, tax, subtotal, total, payment), joins split item names and prices across lines, keeps "you saved" lines out of totals, and reads tax rates like `7.5%`.

You can add store-specific rules as JSON files in `MONEYHUB_RECEIPT_PACKS` (matching the store, discount words, tax letters, and savings checks). None ships by default, so stores use the general rules; Walmart, Target, and Costco use their own built-in readers.

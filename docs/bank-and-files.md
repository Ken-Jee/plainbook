# Your bank and your files

Two ways to get your money in: connect a bank, or add files.

## Connect a bank

Pick one:

| Way | Good for |
|---|---|
| [Plaid](#plaid) | Many banks. You make your own Plaid developer account and use its keys. |
| [SimpleFIN](#simplefin) | A bridge service: one setup token covers your banks. Up to 2 years of history. |
| [A file](#a-file-from-your-bank) | Any bank that exports CSV, OFX or QFX. No account needed. |

> These connections are tested against stand-ins, not live banks. Try a Plaid **sandbox** account or a
> file first.

### How your bank keys are kept

Only the **sync** worker talks to your bank. It keeps your bank keys encrypted with a key of its own,
`MONEYHUB_BANK_KEY`. The web app reads your transactions but can never read those keys, and never
writes to the bank data. This is enforced, not just a convention:

- `moneyhub serve` refuses to start when `MONEYHUB_BANK_KEY`, `PLAID_CLIENT_ID`, `PLAID_SECRET`,
  `MONEYHUB_SIMPLEFIN_ACCESS_URL` or `MONEYHUB_SIMPLEFIN_SETUP_TOKEN` (or any `_FILE` form) is in its
  environment.
- The web process's read-only view of the bank data cannot read the encrypted token column.
- `bank-key --out` and `MONEYHUB_BANK_KEY_FILE` refuse a path inside the data folder (links are
  followed), because the web, jobs and photo-reader services share that folder.
- Plugins and the photo reader start with an empty environment, and plugins are never loaded in a
  process that holds bank keys.

Keep a copy of `MONEYHUB_BANK_KEY` somewhere safe. Without it, your saved bank connections can't be
read and you would have to connect again.

### Plaid

**1.** Make a Plaid developer account and copy your client ID and secret.

**2.** Write them into `.env.sync`, with a new bank key:

```sh
cat > .env.sync <<'EOF'
MONEYHUB_BANK_SOURCE=plaid
PLAID_ENV=sandbox
PLAID_CLIENT_ID=your-client-id
PLAID_SECRET=your-secret
EOF
python3 -c "import base64, os; print('MONEYHUB_BANK_KEY=' +
  base64.urlsafe_b64encode(os.urandom(32)).decode())" >> .env.sync
chmod 600 .env.sync
```

Use `PLAID_ENV=production` when you're ready for your real bank.

**Or keep the bank key in a file** that only the sync service gets, instead of `MONEYHUB_BANK_KEY` in
`.env.sync`:

```sh
python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" \
  > secrets/moneyhub_bank_key
chmod 600 secrets/moneyhub_bank_key
sudo chown 10001:10001 secrets/moneyhub_bank_key
echo 'COMPOSE_FILE=compose.yaml:compose.bank-key.yaml' >> .env
```

`compose.bank-key.yaml` mounts it into the sync service as `MONEYHUB_BANK_KEY_FILE`; the other
services never see it.

**3.** Restart with `docker compose up -d`, open the app and choose **Add a bank**. Plaid's own window
opens; when you finish, the sync worker saves the connection and pulls your transactions.

#### Already have a Plaid access token?

Register it without the Plaid window. The token is read from stdin and never shown:

```sh
printf '%s\n' "$PLAID_ACCESS_TOKEN" | moneyhub bank-token \
  --item item_existing --env sandbox --institution-name "My bank"
```

### SimpleFIN

Make a SimpleFIN Bridge connection and copy its setup token into `.env.sync`:

```sh
MONEYHUB_BANK_SOURCE=simplefin
MONEYHUB_BANK_KEY=...
MONEYHUB_SIMPLEFIN_SETUP_TOKEN=the-setup-token
```

The first sync trades the setup token for a long-lived link and saves it encrypted. If you already
have that link, set `MONEYHUB_SIMPLEFIN_ACCESS_URL` instead.

SimpleFIN allows about 24 requests a day, so Plainbook syncs it every 4 hours. Each sync looks back
7 days to catch late changes.

The SimpleFIN link must be `https` and point at a public address: links to this machine, your local
network or link-local addresses are refused (plain `http` is only allowed to `127.0.0.1`, for a test
stand-in). An answer larger than 10 MB is refused.

### A file from your bank

Download a CSV, OFX or QFX export from your bank's website, then:

```sh
moneyhub intake statement.csv --preset signed-amount --account checking
```

CSV files differ from bank to bank. A **preset** names the column layout; see
[Bank statements](#bank-statements) for the list.

### How often it syncs

The sync worker syncs every 30 minutes (every 4 hours for SimpleFIN), and right away when you tap
**Resync now** or connect a bank.

### Without Docker

Run the sync worker as its own process, with the bank settings in its environment only:

```sh
export MONEYHUB_DATA_DIR="$PWD/data" MONEYHUB_BANK_SOURCE=plaid
export PLAID_ENV=sandbox PLAID_CLIENT_ID=... PLAID_SECRET=...
moneyhub bank-key --out "$HOME/.config/plainbook-bank.key"
export MONEYHUB_BANK_KEY_FILE="$HOME/.config/plainbook-bank.key"
moneyhub sync --watch
```

Do this in its own shell: `moneyhub serve` refuses to start with these settings in its environment.
`bank-key --out` writes a new key to a file only you can read, once; it won't overwrite one, and it
refuses a path inside the data folder. `moneyhub sync` runs one sync and exits, which is a quick way
to check a connection.

`moneyhub link --page` serves Plaid's window from the sync machine, on 127.0.0.1 only. The page is
plain HTTP, so to open it from another device on your network add `--lan --bind <this machine's
private address>`; the link tokens then cross your network unencrypted (behind a long random
address).

## Add files

Hand Plainbook a file and it works out what it is: a bank statement, an order export, a receipt or a
bill. It keeps one copy of each file, even if you add it twice.

```sh
moneyhub intake statement.csv --preset signed-amount --account checking
```

It prints what it found and loaded.

| You add | It becomes |
|---|---|
| A bank CSV, OFX or QFX | Transactions |
| An order export (Amazon, Apple, eBay, Walmart) | One receipt per order, matched to its charge by amount, date and store |
| A receipt (text or photo) or a bill statement (text or PDF) | Read and checked, and recorded as `parsed` |
| A zip | Each file inside it, one level deep |

To add receipt photos and PDFs in the app itself, set `MONEYHUB_RECEIPTS=1`. A JPEG photo is saved
without its metadata (EXIF, XMP, IPTC: the camera's location, device and time); only the orientation
is kept. PNG and HEIC photos are saved as sent, so a HEIC from a phone may still carry its location.

Files you add are checked against their names: a `.pdf` must start like a PDF, and a `.jpg`,
`.png` or `.heic` like that kind of image, before anything reads it.

### Handy options

| Option | What it does |
|---|---|
| `--account`, `--institution`, `--currency` | Fill in what the file leaves out |
| `--preset NAME` | Pick a CSV column layout (below) |
| `--watch DIR` | Pick up every new file in a folder, checking every 5 seconds |
| `--retry SHA` | Try again on a file that failed |

### Bank statements

CSV files differ from bank to bank. A preset names the column layout, not the bank:

`signed-amount` · `debit-credit` · `card-positive` · `positional-no-header` ·
`quoted-withdrawal-deposit` · `iso-date-signed` · `card-clearing-date`

None has been checked against a real bank's export yet, so each one is marked
`(unverified layout)`. A preset needs the exact column names: if `intake` reports `failed=1`, use
`moneyhub import-file --map` instead. If none fits, `moneyhub import-file` takes your own column map; see
[Reference](reference.md#adding-data).

### Order exports

The order layouts are made up, because no real Amazon, Apple, eBay or Walmart export was available.
A real export with other column names won't match yet. Loaded orders are marked `(synthetic layout)`.

### Receipt photos

Plainbook reads receipts from text. To read photos too, turn on the optional photo reader (OCR):

```sh
docker compose --profile ocr up -d
```

It watches the `intake-inbox` folder in your data volume. A photo it can't
read is marked for you to enter by hand. The photo reader is new: it hasn't been tried on real
photos yet.

#### A more detailed receipt reader

`MONEYHUB_RECEIPT_GRAMMAR=v2` turns on a newer reader, off by default. It sorts each line (item,
discount, weight, tax, subtotal, total, payment), joins a name to a price on the next line, keeps
"you saved" lines out of the totals, and reads tax rates like 7.5%.

You can teach it a store's quirks with a JSON file in the folder named by `MONEYHUB_RECEIPT_PACKS`:
how to spot the store, its words for totals and discounts, what its tax letters mean, and sums to
check its printed savings. None ships with Plainbook, so every store uses the general rules. Walmart,
Target and Costco keep their own readers.

# Your bank and your files

Two ways to get your money in: connect a bank, or add files.

## Connect a bank

Use one, or several together:

| Way | Good for |
|---|---|
| [Plaid](#plaid) | Many banks. You make your own Plaid developer account and use its keys. |
| [SimpleFIN](#simplefin) | A bridge service: one setup token covers your banks. Up to 2 years of history. |
| [A file](#a-file-from-your-bank) | Any bank that exports CSV, OFX or QFX. No account needed. |

Plaid and SimpleFIN are paid services run by other companies, not by Plainbook.

> These connections are tested against stand-ins, not live banks. Try a Plaid **sandbox** account or a
> file first.

### How your bank keys are kept

Only the **sync helper** (the `sync` service, `moneyhub sync --watch`) talks to your bank. It keeps your
bank keys locked with a key of its own, the **bank key**. The web app reads your transactions but can't
read those keys, and only ever opens the bank data read-only (the file itself is on a volume every
service can write; see [Known limits](../SECURITY.md#known-limits)).

**The bank key.** On its first start, the sync helper makes a bank key if you haven't given it one. Under
Docker it goes on the `bank-key` volume, which only the sync service mounts; without Docker it goes in
`~/.config/plainbook/bank.key`. You can give your own instead, as `MONEYHUB_BANK_KEY` or
`MONEYHUB_BANK_KEY_FILE` in the sync helper's settings.

**Keys you type in the app.** When you enter SimpleFIN or Plaid keys on **Connections**, your browser
locks them with the sync helper's public key before they leave the page. The web server only passes the
locked keys on: it has no key that opens them and never stores them. The sync helper opens them, checks
them, and stores them in the bank data, locked with the bank key. This relies on the public key being
the helper's own: under Docker only the sync service can write it; without Docker, anything running as
your user could replace it (see [Known limits](../SECURITY.md#known-limits)).

Your browser can lock keys only on a secure page: HTTPS, or `localhost` on the server itself. On a plain
`http://` address on your network, the app asks first. You can send the keys to your server, which locks
them the moment they arrive and keeps no copy (they pass through it once), or set them up from the command
line as below.

To replace keys saved in the app, you enter the current ones too, so someone who gets into your signed-in
app can't swap in their own Plaid account. This doesn't protect a source you haven't set up yet. Lost the
current ones? On the server, run this, then set them up again:

```sh
docker compose exec sync moneyhub bank-settings --forget simplefin    # or plaid; with Docker
moneyhub bank-settings --forget simplefin                             # without Docker, as the sync helper's user
```

**Settings files win.** Keys in the sync helper's own settings (`.env.sync`, or its environment) always
win: the app shows that source as **Set by server settings** and doesn't let you change it there.

This is enforced, not just a convention:

- `moneyhub serve` refuses to start when `MONEYHUB_BANK_KEY`, `PLAID_CLIENT_ID`, `PLAID_SECRET`,
  `MONEYHUB_SIMPLEFIN_ACCESS_URL` or `MONEYHUB_SIMPLEFIN_SETUP_TOKEN` (or any `_FILE` form) is in its
  environment.
- The web process's read-only view of the bank data cannot read the locked bank tokens or saved keys.
- The bank key file must be outside the data folder (links are followed), because the web, jobs and
  photo-reader services share that folder.
- Plugins and the photo reader start with an empty environment, and plugins are never loaded in a
  process that holds bank keys.

#### Save a copy of your bank key

Without the bank key, your saved bank connections can't be opened and you would have to connect again.
**Connections** asks you to save a copy. Tap it, then:

**Get a recovery code**. The app shows a 28-character code with a **Copy** button. Put it in your password
manager (Passwords, Bitwarden, 1Password), tick **I saved this code**, then tap **Save this code**.

The first code also needs a **pairing code** that the sync helper prints to its own log, so only someone
with access to your server can save one. It works once, for 15 minutes; when it runs out the helper
prints a new one. Find it with:

```sh
docker compose logs sync | grep "pairing code" | tail -1     # with Docker; without Docker, look in the helper's output
```

A new code replaces the old one and needs the current code (or the pairing code, if you lost it). A new code doesn't make the old one harmless: the old code still opens older backups. If a code leaked, make a new bank key.

The app also shows your bank key's fingerprint. Keep it with the code, so you can check the key that
comes back after a reinstall is yours.

Your browser locks the code to the sync helper before it leaves the page, and the helper keeps only a
locked copy of the bank key, in the bank data. This needs the page over https (or on `localhost`). A web server that has been taken over sees any recovery code or pairing code this page shows or takes. With either it can open the bank key, since it already has the bank data, and it can save a code of its own in place of yours. See
[SECURITY.md](../SECURITY.md#copies-of-the-bank-key).

Or copy the key file itself. **Or copy the key on your server** in the same sheet shows the command:

```sh
docker compose exec sync moneyhub bank-key --show     # with Docker
moneyhub bank-key --show                              # without Docker, as the user that runs the sync helper
```

It prints the key and a short fingerprint; the app shows the same fingerprint so you can tell you have
the right one. Keep that copy away from your backups: a backup plus the key opens your bank
connections.

#### Bring back your bank key

After a reinstall that kept your data but lost the bank key (the `bank-key` volume, or
`~/.config/plainbook`), the sync helper waits instead of starting fresh, and **Connections** shows
**Bring back your bank key**. Paste your recovery code and tap **Bring it back**. If the helper's own
folder was lost too (with Docker it lives on the same `bank-key` volume), the app also asks for the
pairing code from the helper's log. The helper checks the key opens your
connections, saves it where it keeps it, and carries on. The app and the helper's log then show the key's
fingerprint: check it matches the one you kept. Wrong tries are limited to 5 every 15 minutes. You can
also put a saved key file back where the helper keeps it and restart the helper.

**Lost the bank key with no copy?** Those connections can't be opened. Make a new key on purpose, clear
the keys saved in the app, and connect again:

```sh
docker compose run --rm sync moneyhub bank-key --out /bank-key/bank.key            # with Docker
docker compose run --rm sync moneyhub bank-settings --forget simplefin             # and plaid
moneyhub bank-key --out ~/.config/plainbook/bank.key                               # without Docker
```

### Plaid

**1.** Make a Plaid developer account and copy your client ID and secret.

**2.** In the app, go to **Connections** and tap **Connect with Plaid** (or **Add a bank**). The first
time, it asks for your Plaid keys: the client ID, the secret, and **Sandbox** (test banks) or
**Production** (your real banks). The redirect address is filled in as your app's address plus `/connect`;
add it to your Plaid dashboard's allowed redirect URIs, or leave it empty. Plaid accepts only an `https`
redirect.

**Or write them into `.env.sync`** instead. Settings there win over keys saved in the app:

```sh
cat > .env.sync <<'EOF'
MONEYHUB_BANK_SOURCE=plaid
PLAID_ENV=sandbox
PLAID_CLIENT_ID=your-client-id
PLAID_SECRET=your-secret
EOF
chmod 600 .env.sync
```

Use `PLAID_ENV=production` when you're ready for your real bank.

**Or keep the bank key in a Docker secret** of your own, instead of the `bank-key` volume:

```sh
python3 -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())" \
  > secrets/moneyhub_bank_key
chmod 600 secrets/moneyhub_bank_key
sudo chown 10001:10001 secrets/moneyhub_bank_key
echo 'COMPOSE_FILE=compose.yaml:compose.bank-key.yaml' >> .env
```

`compose.bank-key.yaml` mounts it into the sync service as `MONEYHUB_BANK_KEY_FILE`; the other
services never see it.

**3.** Choose **Add a bank**. The first time, it asks which Plaid plan you have (your Plaid dashboard
shows it). For **Trial**, it also asks how many banks you've already connected on that Plaid account.
Pick **Not sure** if you don't know: you can still add a bank, but the app can't tell you what Plaid will
charge. Then it shows what one more bank costs. Tick the box and choose **Continue to Plaid**. Plaid's
own window opens; when you finish, the sync helper saves the connection and pulls your transactions. To
change your plan later, choose **Change plan** on the same screen; **Change Plaid keys** is there too.

#### Already have a Plaid access token?

Register it without the Plaid window. The token is read from stdin and never shown:

```sh
printf '%s\n' "$PLAID_ACCESS_TOKEN" | moneyhub bank-token \
  --item item_existing --env sandbox --institution-name "My bank"
```

### SimpleFIN

SimpleFIN Bridge is a paid service run by someone else. Make an account there, connect your banks, and
copy a setup token. Then, in the app, go to **Connections**, tap **Connect with SimpleFIN** and paste
it. The sync helper trades the setup token for a long-lived link, saves that locked, and syncs right away.
A setup token works once; to change accounts later, make a new one and paste it with the current one.

**Or put it in `.env.sync`**, which wins over the app:

```sh
MONEYHUB_BANK_SOURCE=simplefin
MONEYHUB_SIMPLEFIN_SETUP_TOKEN=the-setup-token
```

The first sync trades the setup token for a long-lived link and saves it locked. If you already
have that link, set `MONEYHUB_SIMPLEFIN_ACCESS_URL` instead.

SimpleFIN allows about 24 requests a day, so Plainbook syncs it every 4 hours. Each sync looks back
7 days to catch late changes.

The SimpleFIN link must be `https` and point at a public address: links to this machine, your local
network or link-local addresses are refused (plain `http` is only allowed to `127.0.0.1`, for a test
stand-in). An answer larger than 10 MB is refused.

### A file from your bank

Download a CSV, OFX or QFX export from your bank's website (usually under Statements or Export).
OFX and QFX work best. In the app, go to **Connections** and tap **Upload a bank file**: no Plaid
needed. Or, from the command line:

```sh
moneyhub intake statement.csv --preset signed-amount --account checking
```

CSV files differ from bank to bank. A **preset** names the column layout; see
[Bank statements](#bank-statements) for the list.

### How often it syncs

The sync helper syncs each source every 30 minutes (every 4 hours for SimpleFIN), and right away when you
tap **Resync now** or connect a bank. A source in the helper's own settings and the ones you set up in the
app all sync.

### Without Docker

Run the sync helper as its own process, in its own shell:

```sh
export MONEYHUB_DATA_DIR="$PWD/data"
moneyhub sync --watch
```

On first start it makes the bank key in `~/.config/plainbook/bank.key` (set `MONEYHUB_BANK_KEY_FILE` for
another place outside the data folder). Then set up SimpleFIN or Plaid in the app, or give the helper its
bank settings in its environment, which win over the app:

```sh
export MONEYHUB_BANK_SOURCE=plaid PLAID_ENV=sandbox PLAID_CLIENT_ID=... PLAID_SECRET=...
moneyhub sync --watch
```

Keep these settings out of the app's shell: `moneyhub serve` refuses to start with them in its
environment. `bank-key --out FILE` writes a new key to a file only you can read, once; it won't
overwrite one, and it refuses a path inside the data folder. `moneyhub sync` runs one sync and exits,
which is a quick way to check a connection.

`moneyhub link --page` serves Plaid's window from the sync machine, on 127.0.0.1 only. The page is
plain HTTP, so to open it from another device on your network add `--lan --bind <this machine's
private address>`; the link tokens then cross your network unencrypted (behind a long random
address).

## How charges get sorted

Each charge takes its category from the first of these that has one:

1. **You:** a category you set on a charge, a rule, or your answer for a merchant.
2. **Your bank's category**, when it gives a real one.
3. **Plainbook's built-in list**, when the bank says "other" or gives nothing. It knows several hundred
   well-known US merchants, plus a few plain rules: Zelle, Venmo and Cash App go to *Zelle, Venmo and
   the like*; pay-advance apps such as Earnin go to *Pay advance in and out*; crypto exchanges and
   brokers go to *Transfers*; and words such as *pizza*, *sushi* or *coffee* go to *Food out*. Money
   coming in is only sorted into transfers. It needs no key, and nothing leaves your machine.

Anything left is **Unsorted**. When the bank gives no merchant name, the list also tidies the name, so
`Pos Debit 1234 Dd *doordash Mcdon` shows as DoorDash and its charges group together.

Built-in guesses aren't marked as confirmed, so they show up under **Check these**, biggest first.
Your answer there becomes a rule for every past and future charge from that merchant, and the bank or
the list never overrides it. To sort the rest, or to split a broad category finer, give an
[AI assistant](ai-agents.md) a key that may write transactions. The list itself is
`moneyhub_oss/builtin_sort.json`, and fixes to it are welcome.

## Add files

Hand Plainbook a file and it works out what it is: a bank statement, an order export, a receipt or a
bill. It keeps one copy of each file, even if you add it twice.

```sh
moneyhub intake statement.csv --preset signed-amount --account checking
```

It prints what it found and loaded.

To add a bank file without the command line, tap **Upload a bank file** on **Connections** and pick
the file. The app shows **Importing…**, then how many transactions it added, how many were already
there, and how many accounts it added to. The same file uploaded again is skipped. If the app can't
tell how a CSV is laid out, it says so and lets you pick a [layout](#bank-statements) and try again;
a CSV that fits none of them still needs `moneyhub import-file --map` for now.

The web app saves the uploaded file in `<data>/file-uploads`; the `jobs` worker imports it
within a few seconds (its `uploads` job). If the worker hasn't run in the last 90 seconds (for
example `moneyhub demo`, or `moneyhub serve` without `moneyhub schedule`), the web app imports
the file itself. Neither holds your bank keys.

| You add | It becomes |
|---|---|
| A bank CSV, OFX or QFX | Transactions |
| An order export (Amazon, Apple, eBay, Walmart) | One receipt per order, matched to its charge by amount, date and store |
| A receipt (text or photo) or a bill statement (text or PDF) | Read and checked, and recorded as `parsed` |
| A zip | Each file inside it, one level deep |

You can add receipt photos and PDFs in the app itself (set `MONEYHUB_RECEIPTS=0` to turn this off). A JPEG photo is saved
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

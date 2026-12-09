# Install and run

How to set Plainbook up, reach it from your phone, and keep it backed up and up to date.

## Install

Plainbook runs as a few small services on one machine. Docker is the easiest way. You can also run
the native binary directly.

Just looking? The [demo](../README.md#try-the-demo) needs no password and no bank.

### With Docker

You need Linux with Docker Engine and Compose v2. In a copy of this repository:

**1. Make the (empty) password file.** Compose needs it to exist:

```sh
mkdir -p secrets && chmod 700 secrets && touch secrets/moneyhub_password
```

**2. Start it:**

```sh
docker compose up -d --build
```

**3. Open http://127.0.0.1:8151 and create your password.** The app asks for a setup code first, so
nobody else who reaches a fresh server can claim it. The code is in the app's log:

```sh
docker compose logs app | grep "setup code"
```

It works once. `docker compose exec app moneyhub setup-code` makes a new one. Wrong codes are only
slowed down, never locked; if that still gets in your way (say, someone else keeps guessing through the
same proxy), put a password in `secrets/moneyhub_password` and restart instead. After that, the app
offers Face ID (or your device's passkey) for next time. Only a scrambled (scrypt) copy of the
password is kept, in the app's data.

Rather keep the password in that file? Put it in before step 2 (8 characters or more; the app refuses
the sample below). A password in the file always wins over one made in the app:

```sh
printf '%s' 'pick-a-long-passphrase' > secrets/moneyhub_password
chmod 600 secrets/moneyhub_password
sudo chown 10001:10001 secrets/moneyhub_password
```

The app runs as user 10001 inside the container, so a file with a password in it must belong to that
user. No sudo? `docker run --rm -v "$PWD/secrets:/s" alpine chown 10001:10001 /s/moneyhub_password`
does the same.

That starts three services: the **app** you open in a browser, a **sync** worker that talks to your
bank (it never gets the sign-in password), and a **jobs** worker for reminders and backups. To connect a
bank, open **Connections** in the app, or see [Connect a bank](bank-and-files.md#connect-a-bank).

#### Good to know

- **Only this machine can reach it.** The port listens on 127.0.0.1. To use it from your phone, put
  it [behind HTTPS](#reach-it-from-your-phone).
- **Another port:** `MONEYHUB_PORT=9000 docker compose up -d`.
- **Your data** lives in the Docker volume `data`: the databases, receipt photos, logos and
  `backups/`. `docker compose down` keeps it. `docker compose down -v` deletes it.
- **Your bank key** lives in the volume `bank-key`, which only the sync worker mounts. The sync worker
  makes it on first start; the app asks you to save a copy. `docker compose down -v` deletes it too.
  The sync worker also publishes its public key in the volume `helper`, which the app mounts read-only.
- **Is it running?** `docker compose ps`, `docker compose logs -f app` or
  `curl localhost:8151/api/health`.

#### Two settings files

| File | Read by | Holds |
|---|---|---|
| `.env` | the app and its workers | app settings (optional; start from `.env.example`) |
| `.env.sync` | the sync worker only | bank keys, if you'd rather not enter them in the app (optional) |

The app never reads `.env.sync`, so a leaked `.env` can't leak a bank key. Keys in `.env.sync` win over
keys entered in the app. Both files are already in
`.gitignore`; keep them readable only by you (`chmod 600`). Every setting is listed in
[Reference](reference.md#settings).

### Without Docker

You need Rust 1.99.1 or newer, a C compiler, pkg-config and the OpenSSL development headers. The core runtime does not need Python. In a copy of this repository:

```sh
cargo install --path rust/crates/server --bin moneyhub --locked --features workers/bundled
export MONEYHUB_DATA_DIR="$PWD/data"
moneyhub serve
```

Open http://127.0.0.1:8151 and create your password with the setup code `serve` prints when it starts
(`moneyhub setup-code` makes a new one). To set it on the command line instead, start with
`MONEYHUB_PASSWORD='pick-a-long-passphrase' moneyhub serve` (your own passphrase; the app refuses the
sample). A password set that way always wins. Bank sync runs as its own process: see
[Connect a bank](bank-and-files.md#without-docker). `serve` refuses to start if any bank setting
(`MONEYHUB_BANK_KEY`, `PLAID_CLIENT_ID`, `PLAID_SECRET`, `MONEYHUB_SIMPLEFIN_ACCESS_URL`,
`MONEYHUB_SIMPLEFIN_SETUP_TOKEN`, or their `_FILE` forms) is in its environment, so don't export them
in the shell you start the app from.

The app finds the sync helper through `MONEYHUB_HELPER_DIR` (default `~/.config/plainbook/helper`), and
the helper keeps its own record in `MONEYHUB_SYNC_STATE_DIR` (default `~/.config/plainbook`). With the
defaults both processes agree because they share a home folder. If you start them with different
`HOME`s or as different users, set `MONEYHUB_HELPER_DIR` to the same folder for both, and keep
`MONEYHUB_SYNC_STATE_DIR` the same for every sync command. The helper makes those folders owner-only,
like the data folder, so running the app and the helper as separate users isn't supported yet.

To skip sign-in while you try things out (only allowed on 127.0.0.1):

```sh
MONEYHUB_NO_AUTH=1 moneyhub serve --bind 127.0.0.1
```

Without sign-in, Plainbook answers only requests made straight to `localhost`, `127.0.0.1` or
`[::1]` on that computer. Requests for any other host name (which is how a hostile web page would try
to reach it) are refused, and so are requests carrying the usual proxy headers (`X-Forwarded-For`,
`Forwarded`, `Via` and similar). Anyone with an account on that computer still has full access, so
set a password for real data.

**Never put this mode behind any proxy, tunnel or port forward.** The proxy check catches common
setups, but not all: a proxy that rewrites the host name to `127.0.0.1` and adds no forwarding header
(nginx with a bare `proxy_pass` and no `proxy_set_header` lines, for example) looks exactly like a
local request and would give everyone who reaches it full access. Plainbook refuses to start in this
mode if `MONEYHUB_ORIGIN` names an address other than this computer, since that means a proxy is
intended. The same applies to a PIN shorter than 8 characters.

### Optional Python plugins

The native core runs without Python. Existing Python plugins run in a separate host process only when `MONEYHUB_PLUGINS` is set.

**A plugin is fully trusted code, and it can read the app's secrets.** It runs as the same user as
the app, so it can read and change everything in the data folder, read any `*_FILE` secret, and read
the running app's environment (including `MONEYHUB_PASSWORD`) through `/proc`. Install only plugins
you would run yourself. What the host does limit:

- It starts with an empty environment plus `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`,
  `TMPDIR`, `PYTHONPATH`, `PYTHONDONTWRITEBYTECODE`, `VIRTUAL_ENV` and the app's non-secret
  `MONEYHUB_*` settings (data folder, bind address, receipts and so on), so it can still run the
  read-only command line. The sign-in password, password hash, PIN, agent, push and webhook keys,
  bank credentials and every `*_FILE` setting are not handed to it. That stops accidental leaks; it
  does not stop a plugin that goes looking for them, as described above.
- It runs from `/` with Python's `-P`, so a stray `.py` file in the folder you start from is never
  imported. Plugin modules must be on `PYTHONPATH` or installed in the plugin environment.
- A plugin that does not answer within 30 seconds is stopped; the app keeps running without plugins
  until it is restarted. Plugin commands run from the command line have no limit.
- Plugins are never loaded in a process that holds bank credentials (the sync worker).

For a native install, keep that host in its own environment:

```sh
python3 -m venv .plugin-venv
.plugin-venv/bin/pip install .
PYTHONPATH="$PWD" MONEYHUB_PLUGIN_PYTHON="$PWD/.plugin-venv/bin/python" MONEYHUB_PLUGINS=plugins.yourplugin moneyhub serve
```

Keep `moneyhub` on the native binary's path. The plugin environment also contains the retained Python fallback; activating it changes which `moneyhub` command runs.

For Docker, use the optional plugin image with the same service definitions:

```sh
docker compose -f compose.yaml -f compose.plugins.yaml up -d --build
```

Put plugin modules under `plugins/` and set `MONEYHUB_PLUGINS=plugins.yourplugin` in your app settings. The folder is mounted read-only into the app and jobs services; the sync service never gets plugins. The core image remains the default when the extra Compose file is omitted.

### Keep the password out of the environment

A password made in the app is already stored this way. For one in the settings, store a scrambled
(hashed) copy instead of the password itself:

```sh
printf '%s' 'pick-a-long-passphrase' | moneyhub passwd-hash
# prints scrypt$...
```

Set `MONEYHUB_PASSWORD_HASH` to that value. In `.env`, wrap it in single quotes, or Docker Compose
will mangle the `$` signs:

```sh
MONEYHUB_PASSWORD_HASH='scrypt$...'
```

It wins over a plain password. New hashes use scrypt cost 131072 (2^17); hashes made by older
versions (cost 16384) still work. A cheaper cost or a hash shorter than 32 bytes is refused at
start-up: make a new one with `moneyhub passwd-hash`.

Wrong passwords are counted per address (an IPv6 address counts by its /64 network). After 5 misses
that address is locked out for 30 seconds, and each further miss doubles the wait, up to 15 minutes.
On top of that there is a limit for the whole install: after 20 misses from any addresses, with no
quiet 10 minutes in between, every password attempt has to wait 5 seconds after the last miss.
Passkey sign-in and existing sign-ins are not affected, so this cannot lock you out of a browser that
is already signed in. Each miss is written to the log with the address it came from, never the
password. The counts survive a restart.

Someone who keeps guessing from changing addresses can keep that whole-install limit going for as
long as they like. So that this cannot keep you out, a browser you have signed in with before skips
the whole-install wait (never its own address's lock): every successful sign-in sets a long-lived
`mh_device` cookie for that. **Sign out everywhere**, `moneyhub sessions revoke-all` and a password
change cancel every such cookie. During a flood, a browser that has never signed in, or has cleared
its cookies, cannot sign in with the password until the flood stops. If that matters, limit who can
reach the sign-in page (a VPN, Tailscale, or an allow-list on your proxy).

A PIN (`MONEYHUB_PIN`) is meant for a copy that only you use on one computer: one shorter than 8
characters is accepted only when Plainbook listens on 127.0.0.1, and Plainbook then answers only
requests made straight to that computer, like `MONEYHUB_NO_AUTH`. Use a password to reach it from
your phone.

### How long a sign-in lasts

A sign-in ends after 30 days without use, and after 90 days in any case. Changing the password (or
the PIN, the hash, or turning sign-in off) ends every existing sign-in the next time Plainbook starts.
To end them all now, choose **Sign out everywhere** in the app's menu, or run:

```sh
moneyhub sessions revoke-all
```

Agent keys, receipt-upload keys and passkeys are separate and keep working; revoke agent and
receipt-upload keys on the AI assistants page. If you
changed your password before upgrading to this version, run `moneyhub sessions revoke-all` once.

### Add it to your home screen

Once it's [behind HTTPS](#reach-it-from-your-phone), open it in your phone's browser and choose **Add to Home Screen**.
It then opens like an app. For reminders, see `MONEYHUB_NOTIFIER` in [Reference](reference.md#settings).

## Reach it from your phone

Plainbook only listens on the machine it runs on. To use it from your phone or another computer, put
a web server in front of it that handles HTTPS, and leave Plainbook itself on 127.0.0.1.

Any such server (a "reverse proxy") works. Two examples:

**Caddy** gets a certificate for you:

```
hub.example.com {
    reverse_proxy 127.0.0.1:8151
}
```

**nginx:**

```
server {
    listen 443 ssl;
    server_name hub.example.com;
    ssl_certificate     /etc/letsencrypt/live/hub.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/hub.example.com/privkey.pem;

    client_max_body_size 16m;   # receipt photos
    location / {
        proxy_pass http://127.0.0.1:8151;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Never expose Plainbook directly to the internet with `MONEYHUB_NO_AUTH`.

### What Plainbook checks

- **Sign-in cookie:** always `HttpOnly` and `SameSite=Lax`, and also `Secure` when the proxy sends
  `X-Forwarded-Proto: https` or when `MONEYHUB_ORIGIN` or `MONEYHUB_ORIGINS` is an `https://`
  address. In that case every response also tells browsers to use HTTPS only
  (`Strict-Transport-Security`).
- **Only your addresses.** When `MONEYHUB_ORIGINS` (or `MONEYHUB_ORIGIN`) is set, a browser request
  for any other host name is refused, apart from `localhost`, `127.0.0.1` and `[::1]`. List every address you use,
  such as a LAN address `http://192.168.1.20:8151`. Agent and receipt-upload keys are not limited this way.
- **Changes must come from the app's own page.** Any request that changes something is refused unless
  the browser says it came from the app itself.

#### If changes are refused behind your proxy

Some older proxies drop the headers that prove where a request came from (`Sec-Fetch-Site` and
`Origin`). Add your public address in `.env`:

```sh
MONEYHUB_ORIGINS=https://hub.example.com
```

Each entry matches one exact address, scheme included: listing `https://hub.example.com` does not allow
`http://hub.example.com`, and a bare `hub.example.com` matches nothing. A request whose `Origin` matches its own `Host` is
always accepted. A request with neither `Origin` nor `Referer` is refused. Setting this also limits
which host names Plainbook answers (see above), so include every address you open it at.

#### Wrong-password lockouts behind a proxy

Behind a proxy, every visitor seems to come from the proxy's address, so one person's wrong passwords
could lock out everyone. If your proxy sets `X-Forwarded-For`, tell Plainbook to count by that instead, in `.env`:

```sh
MONEYHUB_TRUSTED_PROXY=1
MONEYHUB_TRUSTED_PROXY_FROM=172.18.0.1/32
```

Only do this when the app can be reached **only** through the proxy; otherwise someone could pick the
address they're counted under.

`MONEYHUB_TRUSTED_PROXY_FROM` lists the addresses allowed to send that header (default
`127.0.0.1/32,::1/128`). With the shipped `compose.yaml`, a proxy on the same machine reaches the app
through Docker's network gateway (often `172.18.0.1`; the default bridge is `172.17.0.1`), not
127.0.0.1. Check yours with `docker network inspect` before setting it. Anything else is counted under
its own address, whatever headers it sends.

## Backups and updates

### Back up

A backup is one `.tar.gz` file holding your databases, bill statements, receipt photos, added files
and the logo cache, with a list of every file and its checksum.

It uses the configured bank and statement paths, including paths outside the data directory, and
captures the paired app/passkey identity, existing session key, pending receipt/sync markers and
scheduler state. It excludes environment/configuration files and externally supplied secrets.
The output identifies `complete`, `database-only` or `legacy-incomplete` archives. A never-served
headless installation may have no session key; its archive records that absence and remains
incomplete. Backup never generates a key. Incomplete archives cannot preserve missing credentials
and are not full backups.

```sh
moneyhub backup                                  # into <data>/backups/
moneyhub backup --no-files --out /srv/backups    # database-only checkpoint, without media
```

Under Docker the **jobs** service makes one every day and keeps the last 7 daily and 4 weekly
backups.

Backups are not encrypted. Encrypt them before they leave the machine. Besides your financial data,
a backup holds `session.key` and a scrypt verifier of the sign-in password (the app uses it to notice
a password change), so someone with a backup can try to guess the password offline. A long password
makes that impractical.

Configured roots must be absolute and have no symlinked ancestor. A busy sync/intake job can make a
checkpoint fail safely; check its result and retry after the job finishes. The daily scheduler may
wait until its next interval after a failed attempt.

### Restore

A restore checks every file against its checksum before it writes anything. It won't overwrite your
current files unless you add `--force`, and then it retains a generation under
`pre-restore-<time>-<token>/`. The configured external bank and statements are owned restore
destinations too: an existing bank requires `--force`, even when the data directory is empty.
Only the three owned databases' WAL/SHM/journal sidecars move. Sidecars move before new main
database files are installed.

```sh
moneyhub restore /srv/backups/moneyhub-<time>.tar.gz --dry-run    # check only
moneyhub restore /srv/backups/moneyhub-<time>.tar.gz
```

Under Docker, stop the app first:

```sh
docker compose stop app sync jobs
docker compose run --rm app \
  moneyhub restore /data/backups/moneyhub-<time>.tar.gz --force
docker compose start app sync jobs
```

If you run the photo reader (`ocr`), stop and start it too.

Stop intake watchers, local command/MCP clients and any older binary or external SQL writer before
restoring. The current app CLI holds its lifecycle lease through fallback and plugin dispatch;
the standalone `moneyhub-workers` store commands also hold it. Restore requires an exclusive
lease. Help, password hashing, bank-key generation and alias installation do not open app
stores; serve holds the lease in its Hub, and restore takes its own exclusive lease.
An unfinished `restore-journal.json` or `.pending` refuses store opening,
headless jobs and new checkpoints until the complete generation is recovered. Do not bypass the
journal refusal by restarting individual workers.

For a damaged current installation, keep every original file and sidecar. Restore the good archive
to new empty destinations using explicit `MONEYHUB_DATA_DIR`, `MONEYHUB_BANK_DB` and
`MONEYHUB_STATEMENTS` paths. Verify its identity, balances and pending work before changing service
configuration. In-place restore refuses an unreadable current generation and retains an unverified
copy for diagnosis; it does not silently discard damaged originals.

An ordinary failed install rolls back all moved roles and keeps the prior generation. A process
interruption leaves a private journal containing each old/new sibling and the recovery recipe.
Stop all processes before following it. With `installing`, recover every recorded old role, not
just one database; with `committed`, keep the complete installed generation and finish cleanup.
A lone pending journal without a published journal means installation did not begin; retain and
inspect it and staging files before cleanup. Private extraction files can remain in the system
temporary directory after a killed process. These are process-recovery tools, not a promise of
power-loss or cross-filesystem atomicity. Inspect all destinations and the retained generation
after filesystem or power failure, and never start a mixed generation.

Only complete archives with the original session key can preserve existing sign-ins. A restore
returns credential/revocation state to the checkpoint: review later revocations before exposing
the recovered installation. Legacy-incomplete archives do not recover missing credentials.

The destination folder alone does not determine session validity; the restored key, identity and
session records do.

### Update

Get the new version, then:

```sh
docker compose up -d --build
```

Keep `--build`: it rebuilds the image, which is what gives the `helper` and `bank-key` volumes (new in this
version) the right owner when Docker first creates them.

On start, the app upgrades its database to the new version, taking a backup first. Without Docker,
run it yourself:

```sh
moneyhub migrate --status     # what version you're on, and what's waiting
moneyhub migrate              # back up, then upgrade
```

It's safe to run again, and it can skip several versions at once.

### Scheduled jobs

Under Docker, two services run in the background:

| Service | Does |
|---|---|
| `sync` | Syncs your bank every 30 minutes (every 4 hours for SimpleFIN), and right away when you ask |
| `jobs` | Checks for reminders to send every 5 minutes, matches receipts every 30 minutes, makes the daily backup, once a day clears assistant log lines older than `MONEYHUB_AGENT_AUDIT_DAYS`, and every few seconds imports bank files uploaded in the app |

Only the `sync` service talks to your bank, and only it reads `.env.sync`. Jobs that can't run are
skipped, such as receipt matching when `MONEYHUB_RECEIPTS=0`.

To run the jobs that are due once and stop:

```sh
docker compose run --rm jobs \
  moneyhub schedule --once --jobs push,receipts,backup,audit,uploads
```

`schedule --interval <seconds>` runs every job at that interval instead of its own.

# Install and run

How to set Plainbook up, reach it from your phone, and keep it backed up and up to date.

## Install

One line sets up Plainbook on your own computer: the **app** you open in a browser, a **sync** worker that
talks to your bank, and a **jobs** worker for reminders and backups.
These one-line installs are new in 0.1.0.

Just looking? The [demo](../README.md#try-the-demo) needs no password and no bank.

### Mac or Linux

```sh
curl -fsSL https://github.com/Ken-Jee/plainbook/releases/latest/download/install.sh | sh
```

No root needed. It downloads Plainbook for your computer from the latest release, checks it against the
release's `SHA256SUMS`, starts it, and ends like this:

```text
Plainbook 0.1.0 is installed and running.

  Open:        http://127.0.0.1:8151
  Setup code:  ABCD-EFGH-JKLM   (enter it once, to create your password)

It starts by itself when this computer starts.
Update: run the same line again. Stop: plainbook stop. Remove: plainbook uninstall
```

Open the link and enter the setup code. It works once; `plainbook setup-code` makes a new one. The
browser opens by itself when there's a screen to open it on.

Options go after `sh -s --`, as in `curl -fsSL .../install.sh | sh -s -- --port 8200`:

| Option | Does |
|---|---|
| `--port N` | Serve on 127.0.0.1:N instead of 8151. Updates keep it. |
| `--version v0.1.0` | Install that release instead of the latest (a pre-release such as `v0.2.0-rc.1` works too). |
| `--uninstall` | Stop Plainbook and remove the program. Your data and settings stay. |
| `--uninstall --delete-data` | Also delete your data, settings and bank key (it asks first). |
| `--force` | Use a settings or program folder, or replace a service file, that the installer didn't make (see below). |

**Update:** run the same line again, or `plainbook update`. It replaces the program and keeps your data,
port and settings.

An update checks that the app and both workers start. If the switch fails, Plainbook puts the
previous files back when it can do so safely. A new program may have changed the database.
In that case, the installer stops the services and says how to try again, where the logs are, and
where it kept the copy of your data and the older program. Keep that folder private. If the upgrade
is still running after 15 minutes, the installer leaves it running and tells you so.
To use the older version again, see [Go back to the older version](#go-back-to-the-older-version).

**Already set Plainbook up by hand?** The installer marks the folders it makes. If
`~/.config/plainbook` (where the bank key lives) or the program folder is already there without that
mark, it stops and changes nothing, so that two bank sync workers never share one bank key. It also
stops at a `plainbook*.service` unit or `local.plainbook.*` LaunchAgent that it didn't write. Stop the
old setup and move those aside, or run the installer with `--force` to use the folders and replace the
service files. `--uninstall` only stops and removes services and program files the installer set up,
and `--delete-data` only ever deletes folders the installer made.

What it sets up:

| | Linux | macOS |
|---|---|---|
| Program | `~/.local/share/plainbook/bin/plainbook` | `~/Library/Application Support/Plainbook/bin/plainbook` |
| Your data | `~/.local/share/plainbook/data` | `~/Library/Application Support/Plainbook/data` |
| Settings | `~/.config/plainbook/plainbook.env` | the same |
| Bank key | `~/.config/plainbook/bank.key` | the same |
| Background services | systemd user services `plainbook`, `plainbook-sync`, `plainbook-jobs` | LaunchAgents `local.plainbook.app`, `.sync` and `.jobs` |
| Logs | `journalctl --user -u plainbook` (and `-u plainbook-sync`, `-u plainbook-jobs`) | `~/Library/Logs/Plainbook/` |

The services start when you sign in and restart if they stop. On Linux the installer also turns on
"lingering", so they start when the computer does. If your system doesn't allow that, it says so and
gives the one `sudo loginctl enable-linger` line that does. Uninstalling leaves lingering on. Without
systemd (some containers, older WSL), the three run as plain background processes; they don't come back
after a restart until you run `plainbook start`.

**The `plainbook` command** (in `~/.local/bin`) controls it: `plainbook start`, `stop`, `restart`,
`status` and `uninstall`. `plainbook demo` runs a separate demo with made-up data on port 8152; your own
data and settings are not touched. Any other command, like `plainbook backup`, runs with this install's
data folder and settings.

**Settings** go in `~/.config/plainbook/plainbook.env`, one `NAME=value` per line, then
`plainbook restart`. Values are taken as written: `$`, `&`, `;` and spaces need no quotes, and
nothing in the file is ever run. Space at the start and end of a line is dropped (put the value in
quotes to keep it), and so is `export ` in front of a name. Every setting is in [Reference](reference.md#settings).
Bank keys, if you'd rather not enter them in the app, go in `~/.config/plainbook/sync.env`: only the
sync worker reads it.

Without Docker, the app and the sync worker run as the same user, so the app could read the bank key.
Docker keeps them apart; see [Security](../SECURITY.md).

Tested so far: Ubuntu 24.04, Debian 12, Fedora 44 and Alpine 3.20 (as plain background processes) and
Ubuntu 24.04 with systemd, all on x86_64. The program is one static file, so it needs nothing else
installed. Each release also runs the installer on GitHub's Linux (x86_64 and ARM64) and Mac machines
before it is published. To check that a download was built by this project's release workflow:
`gh attestation verify plainbook-x86_64-unknown-linux-musl.tar.gz --repo Ken-Jee/plainbook`.

### Windows

In PowerShell:

```powershell
irm https://github.com/Ken-Jee/plainbook/releases/latest/download/install.ps1 | iex
```

It runs Plainbook in WSL (Windows Subsystem for Linux). If WSL isn't set up yet, it starts the set-up
(Windows asks for permission) and asks you to restart and run the same line again. Then it runs the Mac
and Linux installer inside WSL, offers to turn on systemd there, and adds a hidden item to your Start-up
folder so Plainbook runs when you sign in (a hidden WSL session that keeps WSL running). Open
http://127.0.0.1:8151 in Windows as usual.

Options, set before the line: `$env:PLAINBOOK_PORT = 8200`, `$env:PLAINBOOK_VERSION = 'v0.1.0'`, or
`$env:PLAINBOOK_USE = 'docker'` to use Docker Desktop instead of WSL. To remove it: `$env:PLAINBOOK_UNINSTALL = 1`, then
the same line. If you have both installations, choose `$env:PLAINBOOK_USE = 'docker'` or
`$env:PLAINBOOK_USE = 'wsl'`. Plainbook remembers the Docker engine and project or the WSL
distribution. For an older WSL install, set `$env:PLAINBOOK_DISTRO` to its original distribution name.
Add `$env:PLAINBOOK_DELETE_DATA = 1` to delete that installation's data too. Check the target before
you type `DELETE`. The Linux installer may also ask you to confirm in WSL. If the installer in WSL
stops and suggests `--force`, set `$env:PLAINBOOK_FORCE = 1` and run the line again.

The Windows installer has not been tried on a Windows PC yet. What it runs inside WSL is the Linux
installer tested above.

### Already use Docker?

Docker is optional. You need Docker Engine with Compose v2, or Docker Desktop. In an empty folder:

```sh
curl -fsSLO https://github.com/Ken-Jee/plainbook/releases/latest/download/compose.yaml
tz=$(readlink /etc/localtime | sed -n 's|.*zoneinfo/||p'); tz=${tz:-$(cat /etc/timezone 2>/dev/null)}
touch .env && chmod 600 .env
[ -n "$tz" ] && printf '\nTZ=%s\n' "$tz" >> .env || echo "Time zone not found. Add yours to .env, such as TZ=America/New_York"
docker compose up -d
```

The three middle lines save this computer's time zone in `.env`, a settings file only you can read. Docker uses UTC on its own, so a US evening would count as the next day.

It pulls the image `ghcr.io/ken-jee/plainbook` (for amd64 and arm64) and starts the app, sync and jobs.
Open http://127.0.0.1:8151 and create your password. The app asks for a setup code first, so nobody
else who reaches a fresh server can claim it. The code is in the app's log:

```sh
docker compose logs app | grep "setup code"
```

It works once. `docker compose exec app plainbook setup-code` makes a new one. Wrong codes are only
slowed down, never locked; if that still gets in your way (say, someone else keeps guessing through the
same proxy), [keep the password in a file](#keep-the-password-in-a-file) instead. After that, the app
offers Face ID (or your device's passkey) for next time. Only a scrambled (scrypt) copy of the password
is kept, in the app's data.

**Update:** `docker compose pull && docker compose up -d`. To connect a bank, open **Connections** in
the app, or see [Connect a bank](bank-and-files.md#connect-a-bank).

#### Good to know

- **Only this machine can reach it.** The port listens on 127.0.0.1. To use it from your phone, put
  it [behind HTTPS](#reach-it-from-your-phone).
- **Another port:** `MONEYHUB_PORT=9000 docker compose up -d`.
- **Time zone:** `TZ=America/New_York` in `.env`, then `docker compose up -d`. Use a name with a `/`, as in
  [this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones). Without one, or with a misspelled one, days follow UTC.
- **A set version:** `PLAINBOOK_VERSION=0.1.0 docker compose up -d` (or put it in `.env`). The default is
  the latest release.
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
| `.env` | the app and its workers; each gets only the secrets it needs | app settings (optional; start from `.env.example`) |
| `.env.sync` | the sync worker only | bank keys, if you'd rather not enter them in the app (optional) |

The app never reads `.env.sync`, so a leaked `.env` can't leak a bank key. Keys in `.env.sync` win over
keys entered in the app. Both files are already in
`.gitignore`; keep them readable only by you (`chmod 600`). Every setting is listed in
[Reference](reference.md#settings).

#### Keep the password in a file

Rather keep the password in a file than make it in the app? Put it in `secrets/moneyhub_password` next to
`compose.yaml` (8 characters or more; the app refuses the sample below), get
[`compose.password.yaml`](../compose.password.yaml) too, and start with both files. A password in the file
always wins over one made in the app:

```sh
mkdir -p secrets && chmod 700 secrets
printf '%s' 'pick-a-long-passphrase' > secrets/moneyhub_password
chmod 600 secrets/moneyhub_password
sudo chown 10001:10001 secrets/moneyhub_password
curl -fsSLO https://github.com/Ken-Jee/plainbook/releases/latest/download/compose.password.yaml
docker compose -f compose.yaml -f compose.password.yaml up -d
```

To skip the `-f` flags next time, put `COMPOSE_FILE=compose.yaml:compose.password.yaml` in `.env`. The
app runs as user 10001 inside the container, so the file must belong to that user. No sudo?
`docker run --rm -v "$PWD/secrets:/s" alpine chown 10001:10001 /s/moneyhub_password` does the same. Only
the app gets the file; the workers never do.

Upgrading from a version before 0.1.0 with a password in `secrets/moneyhub_password`? `compose.yaml` no
longer reads that file by itself: add `compose.password.yaml` as above, or the app asks for a setup code.

## Advanced: install by hand

### With Docker, from a copy of the repository

In a copy of this repository, `docker compose up -d --build` builds the image from source instead of
pulling it. Everything in [Docker](#already-use-docker) above applies. To update, get the new version, then run the
same command again; keep `--build`, which also gives the `helper` and `bank-key` volumes the right owner
when Docker first creates them.

### Without Docker

You need Rust 1.99.1 or newer, a C compiler, pkg-config and the OpenSSL development headers. The core runtime does not need Python. In a copy of this repository:

```sh
cargo install --path rust/crates/server --locked --features workers/bundled
export MONEYHUB_DATA_DIR="$PWD/data"
plainbook serve
```

Open http://127.0.0.1:8151 and create your password with the setup code `serve` prints when it starts
(`plainbook setup-code` makes a new one). To set it on the command line instead, start with
`MONEYHUB_PASSWORD='pick-a-long-passphrase' plainbook serve` (your own passphrase; the app refuses the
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
MONEYHUB_NO_AUTH=1 plainbook serve --bind 127.0.0.1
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
PYTHONPATH="$PWD" MONEYHUB_PLUGIN_PYTHON="$PWD/.plugin-venv/bin/python" MONEYHUB_PLUGINS=plugins.yourplugin plainbook serve
```

Run the native `plainbook` here. The plugin environment also holds the Python test copy under the old name `moneyhub`, so while that environment is active, `moneyhub` runs the wrong program.

For Docker, use the optional plugin image with the same service definitions:

```sh
docker compose -f compose.yaml -f compose.plugins.yaml up -d --build
```

Put plugin modules under `plugins/` and set `MONEYHUB_PLUGINS=plugins.yourplugin` in your app settings. The folder is mounted read-only into the app and jobs services; the sync service never gets plugins. The core image remains the default when the extra Compose file is omitted.

### Keep the password out of the environment

A password created in the app is already stored scrambled (hashed). For a password in `.env` or your environment, you can store a hash instead of plain text:

```sh
printf '%s' 'pick-a-long-passphrase' | plainbook passwd-hash
# prints scrypt$...
```

Put that value in `MONEYHUB_PASSWORD_HASH`. In `.env`, wrap it in single quotes so Docker Compose does not change the `$` signs:

```sh
MONEYHUB_PASSWORD_HASH='scrypt$...'
```

A hashed password always wins over a plain password. New hashes use scrypt cost 131072 (`2^17`); older hashes (cost 16384) still work. Anything weaker or shorter than 32 bytes stops the app from starting — make a new hash with `plainbook passwd-hash`.

#### Wrong-password limits

- **Per address:** after 5 wrong guesses from one IP address (or IPv6 `/64` network), that address waits 30 seconds. Each extra miss doubles the wait, up to 15 minutes.
- **Whole server:** after 20 misses from any address without a 10-minute break, every password try waits 5 seconds after the last miss.
- **Existing sign-ins stay working:** passkeys and browsers already signed in are never locked out. Each miss logs the IP address, never the password. Counts survive restarts.
- **Known browsers skip the whole-server wait:** each successful sign-in sets an `mh_device` cookie so a flood of guesses from random addresses does not block a browser you have used before (its own address lock still applies). **Sign out everywhere**, `plainbook sessions revoke-all`, and a password change cancel all known-browser cookies. During a flood, a brand-new browser (or one with cleared cookies) cannot sign in with a password until the flood stops; if that matters, put the sign-in page behind a VPN, Tailscale, or a proxy allow-list.

A PIN (`MONEYHUB_PIN`) is for a local-only copy on one computer. A PIN shorter than 8 characters only works when Plainbook listens on `127.0.0.1` and answers only direct local requests (no proxy), just like `MONEYHUB_NO_AUTH`. Use a password to reach Plainbook from your phone.

### How long a sign-in lasts

A sign-in ends after 30 days unused, or 90 days total. Changing the password, hash, PIN, or sign-in mode ends every sign-in the next time Plainbook starts.

To sign out every device right now, tap **Sign out everywhere** in Settings, or run:

```sh
plainbook sessions revoke-all
```

Assistant keys, receipt upload keys, and passkeys are separate and keep working. Revoke assistant keys and receipt upload keys on the **AI assistants** page. If you changed your password before upgrading to this version, run `plainbook sessions revoke-all` once.

### Add it to your home screen

Plainbook needs a connection to your server to open your accounts and receipts. The browser saves the app files for offline startup. It does not save copies of your financial screens.

Once Plainbook is [behind HTTPS](#reach-it-from-your-phone), open it in your phone's browser and choose **Add to Home Screen**.

### Turn on phone alerts

Plainbook sends alerts straight to your phone's push service, signed with a key only you have. Make that key once. After a one-line install:

```sh
plainbook push-key --generate >> ~/.config/plainbook/plainbook.env
plainbook restart
```

With Docker, in the folder with `compose.yaml`:

```sh
touch .env && chmod 600 .env
docker compose exec -T app plainbook push-key --generate >> .env
docker compose up -d
```

Then open Plainbook on your phone over [HTTPS](#reach-it-from-your-phone) (on an iPhone, from the home screen), go to **Settings**, then **Notifications & alerts**, and tap **Turn on notifications**. **Send a test** checks it.

The command prints two settings lines, and `>>` adds them to your settings file. Keep the key private. If your reminders went to a webhook, they go to your phone instead. The command won't make a second key: a new one would silence every phone until you turned notifications on there again.

## Reach it from your phone

By default, Plainbook only listens on the machine it runs on (`127.0.0.1`). To open it from your phone or another computer, put a small web server (a "reverse proxy") in front of it that adds HTTPS, and leave Plainbook on `127.0.0.1`.

**Caddy** (gets an HTTPS certificate automatically):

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

Never expose Plainbook to the internet with `MONEYHUB_NO_AUTH`.

### What Plainbook checks

- **Sign-in cookie:** always `HttpOnly` and `SameSite=Lax`. The cookie is also `Secure` when the proxy sends `X-Forwarded-Proto: https`, or when `MONEYHUB_ORIGIN` / `MONEYHUB_ORIGINS` has an `https://` address. Only in the second case does every response also carry `Strict-Transport-Security`.
- **Allowed addresses:** when `MONEYHUB_ORIGINS` (or `MONEYHUB_ORIGIN`) is set, browser requests to any other host name are refused (except `localhost`, `127.0.0.1`, and `[::1]`). List every address you open Plainbook at, such as a LAN address `http://192.168.1.20:8151`. Assistant keys and receipt upload keys are not limited this way.
- **Same-site protection:** any browser request that changes data is refused unless it comes from Plainbook's own page.

#### If changes are refused behind your proxy

Some older proxies strip the browser headers (`Sec-Fetch-Site` and `Origin`) that prove a request came from Plainbook. Add your public address in `.env`:

```sh
MONEYHUB_ORIGINS=https://hub.example.com
```

Each entry must include the full scheme (`https://` or `http://`): `https://hub.example.com` does not match `http://hub.example.com`, and a bare host name matches nothing. Requests whose `Origin` matches `Host` are always allowed; requests with neither `Origin` nor `Referer` are refused. Because this setting also limits allowed host names, include every address you use.

#### Wrong-password lockouts behind a proxy

Behind a proxy, every visitor looks like the proxy's IP address, so one person's wrong guesses could lock out everyone. If your proxy sets `X-Forwarded-For`, tell Plainbook to count by that address in `.env`:

```sh
MONEYHUB_TRUSTED_PROXY=1
MONEYHUB_TRUSTED_PROXY_FROM=172.18.0.1/32
```

Only turn this on if Plainbook can be reached **only** through your proxy — otherwise someone could fake their IP address.

`MONEYHUB_TRUSTED_PROXY_FROM` lists which proxy IP addresses may send `X-Forwarded-For` (default `127.0.0.1/32,::1/128`). With the shipped `compose.yaml`, a proxy on the same host reaches Docker through Docker's network gateway (often `172.18.0.1`, or `172.17.0.1` on the default bridge), not `127.0.0.1`. Check your gateway with `docker network inspect`. Any other sender is counted under its own IP address.

## Backups and updates

### Back up

Run a backup at any time:

```sh
plainbook backup                                 # saves to <data folder>/backups/
plainbook backup --no-files --out /srv/backups   # skip photos, uploads and logos
```

With Docker, run it in the app's container: `docker compose exec app plainbook backup`.

Under Docker, the `jobs` service makes a backup every day and keeps the last 7 daily and 4 weekly copies.

A backup is one `.tar.gz` file containing your databases (`hub.sqlite`, `bank.sqlite`, `passkeys.sqlite`), `session.key`, bill statements, receipt photos, uploaded files (including bank files waiting to be imported), logo cache, and a checksum list of every file. It includes configured `MONEYHUB_BANK_DB` and `MONEYHUB_STATEMENTS` paths even if they live outside your data folder. It does **not** include `.env`, `.env.sync`, your bank key, or external secret files.

**Backups are not encrypted.** Encrypt them before copying them off your machine. A backup contains your financial data, `session.key`, and a scrypt password verifier (used to detect password changes), so anyone with a backup file can test password guesses offline. A long password makes that impractical.

#### Backup details

- The command reports whether the archive is `complete`, `database-only`, or `legacy-incomplete`.
- A server that has never been started has no `session.key`; `plainbook backup` never creates one, so that archive is marked incomplete and does not preserve sign-ins.
- Configured folders must be full (absolute) paths with no symlinked parent folders.
- If a bank sync or file import is busy, backup exits safely without writing a bad copy — wait for the job to finish and try again. The daily schedule tries again a minute later. After any other failure it tries again within an hour.
- Plainbook checks the new backup before saving it. If a check fails or the file list exceeds 16 MiB, the daily job fails and keeps your older backups.
- If no daily backup has worked for two days, the dashboard says so and gives the reason. A first backup that fails is reported at once. **Settings → Sync and checks** shows the last backup.
- To turn daily backups off, leave `backup` out of the worker's `--jobs` list. The dashboard then stops asking for them.
- If the computer's clock was ahead for a while, those backups have wrong dates. Plainbook keeps them next to the new ones until it has a week of newer daily backups.

### Restore

Keep the app private until you have signed in and checked your access. Stop the app, sync, jobs, OCR, file watchers and any other clients first. Only use a backup you trust.

**Use `--reset-access` if you revoked anything since the backup or are unsure.** It signs everyone out, forgets known browsers, revokes passkeys, assistant keys and receipt upload keys, and turns off push subscriptions. It removes the password made in the app. It keeps your money records and activity log.

Check the server settings too. Turn off `MONEYHUB_NO_AUTH` and replace any old password, password hash or PIN set on the server or in a secret file. Restore cannot change those settings.

Allow free space for the expanded backup, another copy at the destination and a copy of the files you are replacing. Docker uses the data volume for the temporary copy. On other systems, set `TMPDIR` to a folder with enough space outside the folders being restored.

Don't copy an older `bank.sqlite` back by hand: use `plainbook restore`, or remove `bank.sqlite-journal` with the old file. A journal left there damages the file you put back.

Check the backup first. Replace `backup.tar.gz` with your file name. `--force` replaces the data that is there now; leave it out on a new, empty data folder.

With the one-line install, `plainbook stop` and `plainbook start` cover the app, sync and jobs:

```sh
plainbook stop
plainbook restore /srv/backups/backup.tar.gz --dry-run --reset-access
plainbook restore /srv/backups/backup.tar.gz --force --reset-access
plainbook start
plainbook setup-code    # after --reset-access: a code to make a new password
```

For Docker, stop `ocr` too if you use it. Keep any extra Compose files you use for your sign-in settings.

```sh
docker compose stop app sync jobs
docker compose run --rm app plainbook restore /data/backups/backup.tar.gz --dry-run --reset-access
docker compose run --rm app plainbook restore /data/backups/backup.tar.gz --force --reset-access
docker compose start app
```

Start only the app and keep it private. If the server has no password or PIN set, use the new setup code from startup to create a password. With Docker, run `docker compose logs app` and use the latest code. Sign in, check your balances and add back only the passkeys, keys and notifications you still want. Then start the other services (`docker compose start sync jobs` under Docker) and allow access again.

If you leave out `--reset-access`, an old password, sessions, passkeys, assistant keys, receipt upload keys and push subscriptions can work again. Review each one before allowing access. `plainbook sessions revoke-all` only ends sessions and forgets known browsers. If in doubt, repeat the restore with `--force --reset-access` before restarting.

Restore checks each file before replacing anything. With `--force`, it keeps your current files, including pending uploads and database sidecars, in `pre-restore-<time>-<token>/`. Only uploads in the backup run after restart. Check the old folder before you discard it. Backups made with `--no-files` or older versions may have no pending uploads. A `--no-files` backup leaves the receipt photos, imported files and logos that are already there.

#### If a restore is interrupted or files are damaged

- **Normal failure:** restore puts your previous files back automatically.
- **Killed mid-restore:** start Plainbook, or run the restore again. Either one settles it first and prints what it did: your data from before the restore is put back, or, if every file was already swapped, the restored data is kept. It never leaves a mix of the two. If you moved the data folder in between, Plainbook refuses to start and names the `restore-journal.json` file, which lists each file and the steps. Temporary extraction files may remain in your system temp folder.
- **Damaged current files:** leave every original file and sidecar untouched. Restore your good backup into brand-new empty paths using explicit `MONEYHUB_DATA_DIR`, `MONEYHUB_BANK_DB`, and `MONEYHUB_STATEMENTS` settings, and verify your balances before switching over. In-place restore refuses an unreadable current install and keeps an unverified copy for diagnosis.
- **Power loss or cross-filesystem moves:** these journals recover from stopped processes, not power loss or filesystem failures. After a crash or power outage, inspect all destination folders and `pre-restore-*` files and never start Plainbook with a mix of old and new files.
- **Exclusive lock:** restore takes an exclusive lock on the data folder (`serve`, CLI, plugins, and `moneyhub-workers` hold shared/lifecycle locks; read-only helpers like `--help`, `passwd-hash`, `bank-key`, and `aliases` do not open the databases).

### Update

- **One-line installer** (Mac, Linux, WSL): run the same line again. Windows: run the PowerShell line again.
- **Docker:** `docker compose pull && docker compose up -d`.
- **A copy of the repository:** get the new version, then `docker compose up -d --build`. Keep `--build`, so
  Docker makes new volumes (`helper` and `bank-key`) with the right file owner.

The first time a new version starts, it saves your databases as `moneyhub-before-v<new version>-<time>.tar.gz`
in `backups/`, then upgrades them. It does not upgrade if it can't save the copy. Large databases can take a few
minutes on a slow computer. If an upgrade fails and starts again, it keeps using the copy it already made. The newest
three of these copies stay. The daily clean-up leaves them alone. When you run the program by hand, run the upgrade
yourself:

```sh
plainbook migrate --status    # see current version and waiting upgrades
plainbook migrate             # back up, then upgrade
```

`plainbook migrate` is safe to run more than once and can jump across multiple versions.

#### Go back to the older version

This brings back your data as it was just before the update. Anything you added or synced since then is not in it, but
stays in a `pre-restore-<time>-<token>` folder. Restore the copy with the newer program first, then install the older one.
Use the file name you see in `backups`.

With the one-line installer (on a Mac, the data folder is `~/Library/Application Support/Plainbook/data`):

```sh
cd ~/.local/share/plainbook/data
ls backups
plainbook stop
plainbook restore backups/moneyhub-before-v0.1.3-20270115T080000Z.tar.gz --force
curl -fsSL https://github.com/Ken-Jee/plainbook/releases/latest/download/install.sh | sh -s -- --version v0.1.1
```

With Docker:

```sh
docker compose exec app ls /data/backups
docker compose stop app sync jobs
docker compose run --rm app plainbook restore /data/backups/moneyhub-before-v0.1.3-20270115T080000Z.tar.gz --force
touch .env && chmod 600 .env
printf '\nPLAINBOOK_VERSION=0.1.1\n' >> .env
docker compose up -d
```

**If the copy is a folder**, without `.tar.gz` at the end, `plainbook restore` can't read it. Plainbook makes a folder
when the disk is nearly full or the data folder is a link. It holds plain copies of `hub.sqlite`, `bank.sqlite` and
`passkeys.sqlite`. Stop Plainbook, then swap them in from the data folder:

```sh
mkdir before-going-back
mv hub.sqlite* bank.sqlite* passkeys.sqlite* before-going-back/
cp backups/moneyhub-before-v0.1.3-20270115T080000Z/*.sqlite .
```

If you set `MONEYHUB_BANK_DB`, move and replace the bank file at that path instead, and move any `-journal` file beside it too. Under Docker, open a shell in the data
folder first: `docker compose run --rm -w /data app sh`. Then install the older version as above, and check your balances
before you delete `before-going-back`.

### Scheduled jobs

Under Docker, two background services run alongside the web app:

| Service | What it does |
|---|---|
| `sync` (sync helper) | Syncs your bank every 30 minutes (every 4 hours for SimpleFIN), and right away when you ask |
| `jobs` (background jobs) | Checks phone reminders every 5 minutes, matches receipts every 30 minutes, runs the daily backup, trims assistant activity logs older than `MONEYHUB_AGENT_AUDIT_DAYS` once a day, and imports uploaded bank files every few seconds |

Only `sync` talks to your bank and reads `.env.sync`. Disabled jobs (such as receipts when `MONEYHUB_RECEIPTS=0`) are skipped automatically.

To run all due jobs once and exit:

```sh
docker compose run --rm jobs \
  plainbook schedule --once --jobs push,receipts,backup,audit,uploads
```

Use `schedule --interval <seconds>` to run every listed job on one fixed timer instead of each job's default interval.

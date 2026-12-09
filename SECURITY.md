# Security

## Report a problem

Use the **Report a vulnerability** button on this repository's Security tab (GitHub private
vulnerability reporting). Please don't open a public issue.

Please include:

- what an attacker can do, and what they need first (network access, a sign-in, a file you add);
- the steps to show it, or a short proof of concept;
- the version or commit, and how you run it (Docker or not, behind a proxy or not, which sign-in mode).

What to expect: Plainbook is run by volunteers, so this is best effort. We read every report, reply
as soon as we can, and fix confirmed problems in a new release. There is no bug bounty.

## Supported versions

Only the latest release gets security fixes. Update before you report, if you can.

This page describes the Rust app (the `moneyhub` command). The Python copy in `moneyhub_oss/` is a
reference the tests compare against and the host for optional plugins; don't run it as your server.

## In short

- **Sign-in is required**, except on a copy only you use on one computer. Without sign-in, or with
  a PIN shorter than 8 characters, Plainbook answers only direct requests made on that computer.
- **Passwords are hashed**, and wrong guesses are slowed down per address and across the whole install.
- **Sign-ins are random tokens stored hashed.** They end after 30 days unused or 90 days in all,
  when you change the password, or when you choose **Sign out everywhere**.
- **Changes must come from the app's own page**, with a per-session request token, so another
  website can't act for you.
- **Bank keys stay with the sync helper.** The web app refuses to start if it is given them and never
  stores bank keys you type in the app. When your browser locks them first, they can't leak from the
  web process by accident (files, logs, backups, the other containers). That doesn't hold against a web
  process or plugin that sets out to get them: see [known limits](#known-limits).
- **Plugins are fully trusted code.** They are not sandboxed and can read the app's secrets.
- **AI assistants get their own keys**, limited to what you allow, logged and undoable.
- **Files you add are checked** before they are opened.
- **Backups are checked** before a restore writes anything. They are not encrypted.

The details follow, then a list of [known limits](#known-limits).

## Sign-in

With no credential in its settings, `moneyhub serve` starts in **first-run** mode (below). Otherwise
three modes exist, chosen in this order:

- **off**: `MONEYHUB_NO_AUTH=1`. Allowed only when the app listens on loopback (`127.0.0.1`, `::1`
  or `localhost`). Wins over any password that is also set.
- **password**: `MONEYHUB_PASSWORD_HASH` (a pre-made hash) or `MONEYHUB_PASSWORD`. The hash wins if
  both are set. A plain password must be at least 8 characters, and the install guide's sample
  passphrase is refused. A pre-made hash can't be length-checked.
- **pin**: `MONEYHUB_PIN`, used only when no password is set. A PIN of at least 8 characters works
  like a password. A shorter one is allowed only on a loopback address, and then the app is
  local-only (see below).

`MONEYHUB_PASSWORD`, `MONEYHUB_PASSWORD_HASH` and `MONEYHUB_PIN` each also have a `_FILE` form. The
file must not be readable by group or others (`chmod 600`). An empty file counts as unset, so the
shipped Compose file can mount one before a password exists.

### First run: a password made in the app

With none of the settings above, the app asks its first visitor to create a password. To keep someone
else who reaches a fresh server first from claiming it, creating one also needs a **setup code**:

- The server makes the code at start and prints it to its own log; `moneyhub setup-code` (run where the
  server runs) makes a new one, which replaces the old. The code is 12 characters from a 32-symbol set
  (60 bits). Only a SHA-256 of it is kept, in `setup-code.json` in the data folder (`0600`).
- `POST /api/setup` takes the code and the new password (8 characters or more). Wrong codes are only
  paced: 10 a minute per address, none from this computer, and no lock, so nobody can keep the owner
  from setting up a fresh server (60 bits can't be guessed at that pace). Behind a proxy without
  `MONEYHUB_TRUSTED_PROXY`, every visitor shares the proxy's address and its pace; if that gets in the
  way, set `MONEYHUB_PASSWORD` in the settings instead. The code is compared in constant time (ASCII
  letters and digits only) and works once: it is deleted when the password is made, and a lock makes two
  simultaneous tries settle on one password.
- Only a scrypt hash of the password is stored, in `hub.sqlite` (`auth.app_password`), with the same
  parameters as `moneyhub passwd-hash`. Every other sign-in is ended (the Python reference replaces
  `session.key`; the native server revokes every session and known device). Then the
  page offers to turn on Face ID or a passkey.
- **Settings always win.** Once any of `MONEYHUB_NO_AUTH`, `_PASSWORD`, `_PASSWORD_HASH` or `_PIN`
  is set, the password made in the app is ignored and no setup code is made. `moneyhub settings import`
  never brings in `auth.` values.

Until a password exists, the code sits in the server log (`docker compose logs app`). Anyone who can
read that log can claim a fresh server, and anyone who can read it can already reach the host. The
first-run window ends with the first password.

New password hashes use scrypt (`N=2^17`, `r=8`, `p=1`) with a random 16-byte salt, and the check
takes the same time whether it is right or wrong. A supplied hash must use at least `N=2^14`, a salt
of at least 16 bytes and a 32-byte hash; anything weaker stops start-up. Make one with
`moneyhub passwd-hash`.

### Local-only mode

With sign-in off, or with a PIN shorter than 8 characters, Plainbook answers only requests made
straight to `localhost`, `127.0.0.1` or `[::1]` on that computer, on any port:

- **Never put local-only mode behind any proxy, tunnel or port forward.** A request carrying
  `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-Server`,
  `X-Forwarded-Port`, `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP` or `True-Client-IP` is
  refused. That catches common proxy setups, but it is not a guarantee: a proxy that rewrites the
  host name to `127.0.0.1` and adds none of these headers (for example nginx with a bare
  `proxy_pass http://127.0.0.1:8151;` and no `proxy_set_header` lines) looks exactly like a request
  made on the computer itself, and gets full access.
- Start-up is refused when `MONEYHUB_ORIGIN` (the app's own address) is anything other than
  `localhost`, `127.0.0.1` or `[::1]`, because that means a proxy is intended. In this mode
  `MONEYHUB_ORIGINS` only lists web pages whose keyed agent requests are accepted; it never makes the
  app answer another host name.
- A request for any other host name is refused. The host name must be exactly one of those three,
  optionally followed by `:` and a port number; anything else after it is refused. This is what
  stops a hostile web page from reaching it through DNS rebinding. Agent and receipt-upload requests
  that carry a key skip this host-name rule, because the key is checked (a rebinding page has none),
  but not the proxy rule.
- Start-up prints a warning.

Anyone who can use that computer still has full access. Use a password for real data.

The demo (`moneyhub demo`) signs in with the PIN `demo` and is exempt from these rules. It holds only
synthetic data; don't put real data in it.

## Sessions

Signing in (with a password, PIN or passkey) issues a new random token: `mh2_` plus 256 bits from the
system random source. The browser keeps it in the `mh_session` cookie. The server keeps only its
SHA-256 hash, in `hub.sqlite`, and checks it on every request. A new token is issued at every sign-in,
so a sign-in never reuses a token the browser already had.

A sign-in ends when any of these happens:

- 30 days pass without it being used;
- 90 days pass since it was made, however often it is used;
- you sign out in that browser;
- you choose **Sign out everywhere** in the app's menu, or run `moneyhub sessions revoke-all`;
- the sign-in credential changes. At start-up the app compares the password, hash or PIN (and the
  mode) with a fingerprint it saved last time; if it differs, every sign-in is ended and a line is
  logged. The first start of a version with this check has nothing to compare with, so if you
  changed the password before upgrading, run `moneyhub sessions revoke-all` once.

None of these touch passkeys, agent keys or receipt-upload keys. Revoke those separately.

The cookie is `HttpOnly`, `SameSite=Lax` and `Path=/`, with a 90-day `Max-Age`. It is also `Secure`
when the proxy sends `X-Forwarded-Proto: https`, or always when `MONEYHUB_ORIGIN` or any
`MONEYHUB_ORIGINS` entry is an `https://` address. In that case every response also carries
`Strict-Transport-Security: max-age=31536000`.

Expired sign-ins, and ones revoked over a day ago, are deleted at start-up and then at most once a
day.

### What `session.key` does

`session.key` holds 32 random bytes, created on first start with `0600` permissions. It does not sign
sessions. It is the key for the per-session request token described below and for the known-device
cookie (see [Wrong passwords](#wrong-passwords)). Deleting it does not sign anyone out (it only makes
browsers unknown again); use `moneyhub sessions revoke-all` for that. It is included in backups (see
[Your data on disk](#your-data-on-disk)).

## Wrong passwords

Wrong passwords are counted per client address. An IPv6 address counts by its /64 network, since one
machine usually controls a whole /64. The counts are kept in `hub.sqlite`, so a restart does not
clear them.

- **Per address:** after 5 misses the address is locked for 30 seconds, and each further miss doubles
  the wait, up to 15 minutes. A right password from that address clears its count; a quiet hour
  starts it again from zero.
- **Whole install:** after 20 misses from any addresses, with no quiet 10 minutes in between, every
  password attempt waits 5 seconds after the last miss, from every address.
- **Burst limit:** at most 6 password attempts a minute from one address, right or wrong. This is
  kept in memory.

The same rules cover the password check you pass before adding a passkey. Passkey sign-in and
existing sign-ins are not slowed by the password lockout, so a guessing attack can't lock you out of
a browser that is already signed in. A failed passkey sign-in counts toward the burst limit.

**Known browsers skip the whole-install wait.** Someone who keeps sending wrong guesses from changing
addresses can keep the whole-install limit tripped for as long as they keep going, and take the one
check allowed every 5 seconds. So that this cannot keep you out, every successful password sign-in
also sets an `mh_device` cookie: a random value with an HMAC made with `session.key`
(`HttpOnly`, `SameSite=Strict`, `Path=/api`, a 400-day `Max-Age`, and `Secure` under the same rules
as the sign-in cookie). A browser that sends a valid one skips the whole-install wait, but never its
own address's lock or the burst limit, so a stolen cookie still allows only 5 guesses per address
before the doubling lock. The cookie is bound to a value in `hub.sqlite` that
**Sign out everywhere**, `moneyhub sessions revoke-all` and a password change replace, which makes
every existing `mh_device` cookie worthless. Signing out in one browser keeps that browser's.

What this leaves: during such a flood, a browser that has never signed in (or has cleared its
cookies, or signed in before the last revoke or password change) cannot sign in with the password
until the flood stops. Browsers already signed in, browsers that signed in before, and passkeys keep
working. If that matters, limit who can reach the sign-in page (a VPN, Tailscale, or an allow-list on
your proxy).

Behind a reverse proxy, every visitor looks like the proxy unless you set `MONEYHUB_TRUSTED_PROXY=1`
and list the proxy in `MONEYHUB_TRUSTED_PROXY_FROM` (default `127.0.0.1/32,::1/128`). Then the last
`X-Forwarded-For` entry is used. Without that, one person's wrong guesses lock password sign-in for
everyone. See [docs/install.md](docs/install.md#wrong-password-lockouts-behind-a-proxy).

## Requests from other websites

A browser request that changes something needs all three of these:

- **a valid sign-in** (the session cookie);
- **the request token** in the `x-csrf-token` header. It is an HMAC-SHA256 of the session token,
  keyed with `session.key`. The page fetches it from `/api/session`;
- **the origin check.** The `Sec-Fetch-Site` header must be `same-origin` (or `none`). Without that
  header, the `Origin` header (or else `Referer`) must match the request's own `Host`, or be listed in
  `MONEYHUB_ORIGINS`. A request with none of these is refused. Receipt uploads from the browser use
  the strictest form: `Sec-Fetch-Site: none` is refused too.

`MONEYHUB_ORIGINS` is matched as a full origin: `https://hub.example` allows that origin only, and
`http://hub.example` is a different one.

Sign-in (`POST /api/login`) has to work before a session exists. A request with no
`Sec-Fetch-Site` (a command-line client) is accepted, but one that carries the header must be
`same-origin` or `none`, and the body must be JSON. A cross-site or non-JSON sign-in is refused before
it reaches the lockout.

With sign-in off there is no session to tie a request token to, so none is required. The origin check
and the local-only host check above still apply.

### Host names

When `MONEYHUB_ORIGIN` or `MONEYHUB_ORIGINS` is set, a browser request for any host name other than
`localhost`, `127.0.0.1`, `[::1]` or a configured address is refused, in every sign-in mode. List
every address you open the app at. Requests that carry an agent or receipt-upload key are exempt,
because the key itself is checked. `/api/health` is always answered; it shows only the app's asset
version.

Pages are sent with `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer` and a content policy with `script-src 'self'`, `object-src 'none'` and
`frame-ancestors 'none'`. The bank connect page also allows Plaid's script from `cdn.plaid.com`. No
CORS headers are sent, so other sites can't read the app's answers.

## Passkeys

Passkeys are off unless both `MONEYHUB_RP_ID` and `MONEYHUB_ORIGIN` are set. The origin must be
`https://` (or `http://localhost`), and the relying-party id must be its host or a parent domain.
They use `webauthn-rs`.

- Adding a passkey needs a signed-in session and the password (or PIN) typed again within the last
  5 minutes, and it must finish in the same session. With sign-in off, passkeys can't be added.
- The device must verify you (fingerprint, face or device PIN).
- Each challenge is used once, expires after 2 minutes and is kept only in memory.
- Starting a passkey sign-in needs no sign-in, so it is limited to 10 a minute per address.
- They are stored in `passkeys.sqlite`, and listed, added and revoked through `/api/passkeys`. The page
  offers to add one after the password is made and shows **Sign in with Face ID** once one exists.
  Removing one is through the API for now.

Starting a passkey sign-in sends the ids of every registered passkey to the browser, to anyone who
asks. Passkeys here don't have to be stored on the device as discoverable, so the browser needs the
ids to find them. An id is opaque and grants nothing without the device.

## What is logged

Plainbook writes to stderr. Always:

- each wrong password, with the address (or /64 network) it came from and any wait that now applies.
  The password itself is never logged;
- one line when a changed credential ends every sign-in;
- start-up warnings for local-only mode;
- one line when a request crashes, with the method and the route pattern.

With `MONEYHUB_LOG` set, it also logs the method and route pattern of every request, and each request
refused by the host check. Route patterns replace ids with `:id`; query strings and header values are
not logged.

It does not log other refused requests (a failed origin check or a missing request token), cookies or
request bodies. Agent calls go to their own audit log (see [Agent access](#agent-access)).

## Your data on disk

The data folder is created `0700`, and the stores and secrets in it `0600`. The Docker image runs as a
non-root user. The shipped Compose file gives every service a read-only root filesystem, no
capabilities and `no-new-privileges`, and runs the web app, the sync worker and the jobs worker as
separate containers. All of them mount the same data volume read-write.

### Backups

A backup is one `.tar.gz` file with a list of every file, its size and its SHA-256. It holds
`hub.sqlite` (including the sign-in and agent-key records, all stored hashed, and a scrypt verifier of
the sign-in password or PIN), `bank.sqlite` (bank
tokens and bank keys saved in the app stay encrypted), `passkeys.sqlite`, `session.key`, bill statements, receipt photos, added files
and the logo cache. It does not hold the bank key or your settings files.

Because the sign-in records and `session.key` are both in it, a restore brings back the sign-ins and
passkeys that existed when the backup was made, including ones you revoked later. Run
`moneyhub sessions revoke-all` after a restore if that matters.

The password verifier is what lets the app notice a password change at start-up (see
[Sessions](#sessions)). It is kept when you set `MONEYHUB_PASSWORD` or `MONEYHUB_PIN`; with a
supplied `MONEYHUB_PASSWORD_HASH` only a SHA-256 of that hash is kept, which can't be used to test
guesses without the hash itself. It uses the same scrypt settings as a new password hash (`N=2^17`), so
guessing the password from a backup is slow, but it is possible offline: anyone with a backup can try
passwords against it without going through the sign-in limits. A long password makes that
impractical.

**Backups are not encrypted.** Anyone with a backup can read all your financial data. Encrypt them
before they leave the machine.

A restore checks the archive before it writes anything: every file must be listed and match its size
and checksum, no links or unlisted files are allowed, and the list itself is capped at 16 MB. It
refuses when the files would not fit in free temporary space. It won't overwrite current files unless
you pass `--force`, and then it moves them to `pre-restore-<time>-<token>/` instead of deleting them.
The checksums catch a damaged archive, not a deliberately altered one; only restore backups you made.

## Bank keys

Bank tokens, and SimpleFIN or Plaid keys saved in the app, are stored in `bank.sqlite`, always
encrypted with a Fernet key, the **bank key**. A token stored without encryption is refused; there is
no plain-text fallback. Only the sync side (`sync`, `link`, `schedule --jobs sync` and `bank-token`)
loads the bank key or the Plaid and SimpleFIN secrets.

If no bank key is given (`MONEYHUB_BANK_KEY` or `MONEYHUB_BANK_KEY_FILE`), `moneyhub sync --watch` makes
one on first start, `0600`, in `~/.config/plainbook/bank.key`; the shipped Compose file points it at a
`bank-key` volume that only the sync service mounts. It refuses a path inside the data folder. The app
asks you to save a copy, either as a [copy locked by a recovery code](#copies-of-the-bank-key)
or with the command that prints it (`moneyhub bank-key --show`, run on the server); the key itself never
passes through the web process. The sync helper's heartbeat file
(`helper.json`, below) carries a 12-character fingerprint of the key (a SHA-256 prefix) so the app can
tell you which key you saved. If the key is missing but `bank.sqlite` already holds connections locked
with one, the sync helper doesn't make a new key that could not open them: it waits for a saved copy to
be brought back (below) or the key file to be put back, and refuses every other request meanwhile.

The separation is enforced, not just advised:

- `serve` (and `demo`) refuse to start if any of `MONEYHUB_BANK_KEY`, `PLAID_CLIENT_ID`,
  `PLAID_SECRET`, `MONEYHUB_SIMPLEFIN_ACCESS_URL` or `MONEYHUB_SIMPLEFIN_SETUP_TOKEN`, or their
  `_FILE` forms, is in their environment.
- `bank-key --out` and `MONEYHUB_BANK_KEY_FILE` refuse a path inside the data folder, after resolving
  links, so the key can't land on the volume the web app shares.
- The web process opens `bank.sqlite` read-only, through a SQLite authorizer that allows only reads
  and denies the encrypted token column and the saved bank keys.

Under Docker, put bank settings in `.env.sync`, which only the sync service reads, never in `.env`,
which every service reads. Better, give the key to the sync service as a file: `compose.bank-key.yaml`
mounts `secrets/moneyhub_bank_key` into the sync service only (see
[docs/bank-and-files.md](docs/bank-and-files.md)). `bank-token` reads a token from stdin and never
echoes it.

### Copies of the bank key

So a reinstall that loses the bank key doesn't lose the bank connections, the owner can save a copy locked
by a recovery code. Face ID and passkeys only sign in; they never lock or open a copy.

- **The code.** The page makes 28 characters from a 32-symbol set (140 bits) with
  `crypto.getRandomValues`, shows it with a Copy button, and sends it only after the owner ticks
  **I saved this code**. It is never stored. One code at a time; a new one replaces the old in the app, but the old one still opens older backups.
- **How it reaches the helper.** The page seals `{secret, nonce, ...}` to the helper's public key with
  the same ECDH P-256 + HKDF-SHA256 + AES-256-GCM channel as [bank keys typed in the app](#bank-keys-typed-in-the-app).
  The web process only relays the sealed request and refuses it unsealed. The nonce works once.
- **The pairing code.** Anything that can write the data folder's `link/` can seal a request, so the
  first code needs the pairing code the helper prints to its own log (`docker compose logs sync`), never
  to the web side: 12 characters (60 bits), only its SHA-256 kept in the helper's own folder
  (`MONEYHUB_SYNC_STATE_DIR`), good for 15 minutes, used once. A missing or expired one is replaced.
- **Replacing the code** needs the current code, or the pairing code if it was lost. Whether a code
  exists is decided by the helper's own record, not the bank data: `pairing.json` in its own folder,
  outside the data volume, holding a hash of the copy it made, with an HMAC under the bank key. The current
  code must open that copy. Only that copy is listed in the app and counts as saved.
- **How the copy is made.** HKDF-SHA256 from the code (a random 32-byte salt per copy), then AES-256-GCM
  bound to the key's fingerprint. Only the sealed copy is stored, in `bank.sqlite` (`key_copies`), so it
  goes with backups. The web process's read-only view of `bank.sqlite` is denied the sealed column.
- **Bringing it back** works only while the helper has no bank key and the bank data needs one. With the
  helper's record still there, the code alone does it, and the key must be the one the record was
  written under, so a key planted in the bank data is never adopted. With the record lost too (under
  Docker, when the `bank-key` volume is gone), the pairing code is needed as well. The helper checks the
  key has the stored fingerprint and opens the connections, writes its record, then the key file (`0600`,
  new file only, outside the data folder). If anything fails after that, it exits with status 3 and starts
  again clean. It prints the fingerprint to its log, and the app shows it, to compare with the one shown
  when the code was saved.
- **Wrong tries.** Every failed copy or restore request counts: 5 in 15 minutes, then the helper refuses
  them until the window passes. The count is kept in memory, so a restart resets it.

What it doesn't protect against:

- **A leaked code.** The code plus a backup opens the bank connections. Keep it in a password manager,
  not with backups.
- **A web server that has been taken over** sees any recovery code or pairing code this page shows or
  takes, including a new code the page makes for you. With either it can open the bank key, since it
  already has the bank data, and it can save a code of its own in place of yours, so the code you wrote
  down opens nothing while the app says "saved".
- **A replaced code.** A new code doesn't make the old one harmless: the old code still opens older
  backups and older copies of the bank data. If a code leaked, make a new bank key.
- **Anyone who can write `link/` or the data volume** can use up the wrong tries, or delete the copy
  (a denial of service, not a way in).
- **Whoever can write the helper's own folder** (under Docker, only the sync service; without Docker, the
  same user as the web app) can change its record. The HMAC under the bank key catches that while the key
  is present.

### Bank keys typed in the app

**Connections** lets you enter a SimpleFIN setup token or Plaid keys. They go to the sync helper, never
into the web process's storage:

- The sync helper keeps a P-256 key pair, stored encrypted with the bank key. Every 30 seconds it
  publishes the public half, a fresh nonce and a heartbeat in `helper.json`, in `MONEYHUB_HELPER_DIR`.
  Under Compose that is the `helper` volume, mounted read-write only in the sync service and read-only in
  the app, so no other service can put a key of its own there. Without Docker it is
  `~/.config/plainbook/helper`, outside the data folder; see [known limits](#known-limits). Each time the
  helper looks for setup requests it checks that the file still carries its own key; if not, it refuses
  every waiting request and publishes its key again. The app offers key entry only while the heartbeat
  is under 90 seconds old.
- The app takes nothing else in that file on trust. The command it shows for printing the bank key is
  one of two fixed strings (the helper only says whether it runs under Docker), and the fingerprint must
  be 12 hex characters.
- On a secure page (HTTPS, or `localhost`) the browser fetches the current public key and nonce, then
  locks the keys and the nonce before sending them: a fresh ECDH P-256 key, HKDF-SHA256 salted with both
  public keys, and AES-256-GCM, through WebCrypto. The web process checks the shape and size of the
  locked blob (4 KB of keys at most) and writes it to `link/setup-<id>.json` (owner-only) for the sync
  helper. It has no key that opens it.
- On a plain `http://` page browsers don't offer WebCrypto, so the app asks first. If you choose to send
  the keys to the server, the web process locks them the same way the moment they arrive, writes only
  the locked blob, and keeps no copy; the keys are in its memory for that one request. The other choice
  is to set them up from the command line.
- The sync helper opens the blob and requires a nonce it published in the last 10 minutes and that
  hasn't been used, so a copied blob can't be sent again. It checks the keys (it claims a SimpleFIN setup
  token right away) and stores them encrypted in `source_settings`. Each record names its own row inside
  the encryption, so a record copied over another one is refused. Only the outcome comes back, in
  `link/setup-<id>.result.json`, which is deleted once the app reads it, or after 10 minutes. Keys never
  come back.
- The helper answers at most 4 requests at a time, and the web process refuses new ones while 8 are
  waiting. Both read request and result files only if they are regular files of at most 64 KB, without
  following links or waiting on a pipe.
- Replacing saved keys needs the current ones too, so someone in a signed-in browser can't quietly point
  a source you set up at their own Plaid account. The record of which sources were set up in the app,
  with an HMAC of the current SimpleFIN token or Plaid secret keyed with the bank key, is kept in
  `sources.json` beside the bank key (`MONEYHUB_SYNC_STATE_DIR`: the `bank-key` volume under Compose,
  `~/.config/plainbook` otherwise), not in `bank.sqlite`. Deleting the saved keys from the bank data
  doesn't remove it. `moneyhub bank-settings --forget` on the server, in the sync container under
  Docker, clears both when the current keys are lost.
- Keys in the sync helper's own settings always win: while `MONEYHUB_BANK_SOURCE` names a source, or its
  keys are in the environment, the app shows it as **Set by server settings** and refuses to change it.
- Key entry follows the same rules as every other change: signed in, the request token, the origin
  check, and a 64 KB request limit.

### Linking a bank with Plaid

Linking a bank with Plaid passes some short-lived values through your browser and the web process.
The web process writes the link request; the sync worker asks Plaid for a link token, which the
browser uses to open Plaid's window; the browser hands Plaid's one-time `public_token` back to the web
process, which writes it to `link/result.json` (owner-only) for the sync worker. The sync worker
exchanges it for the long-lived access token and stores that encrypted. The access token, the Plaid
secret and the SimpleFIN address never reach the browser or the web process. Leftover result files
are deleted when a link request expires and when the link worker starts.

`moneyhub link --page` serves Plaid's window over plain HTTP. It listens on loopback only unless you
add `--lan`, which prints a warning.

Plaid calls go only to Plaid's hosts over HTTPS, with redirects and proxies off. SimpleFIN, Plaid and
logo fetches refuse private, loopback, link-local and other non-public addresses, checked on the
address actually connected to. Bank answers are capped at 10 MB.

One exception exists for the test suites: when `MONEYHUB_TEST_LOOPBACK_BANKS=1` is set, a SimpleFIN
address or setup token may use plain `http://` to `127.0.0.1`, `localhost` or `::1`, and in Plaid's
sandbox `MONEYHUB_TEST_PLAID_URL` may point at a plain-http stand-in on `127.0.0.1`. Release builds
refuse both without that setting; never set it on a real install. Debug builds (made with plain
`cargo build`, for development) allow them without it.

## Plugins

**A plugin is fully trusted code, and it can read the app's secrets.** It is not sandboxed. It runs as
the same user as the app, so it can read and change everything that user can: the whole data folder
(including `hub.sqlite`, `session.key` and your receipt photos), any `_FILE` secret, and the running
app's own environment through `/proc`, which holds the sign-in password if you set
`MONEYHUB_PASSWORD`. Install only plugins you would run yourself.

What the plugin host does limit:

- It starts with a cleared environment plus `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`,
  `TMPDIR`, Python's own settings and the app's non-secret `MONEYHUB_*` settings. The sign-in
  password, hash or PIN, agent, push or webhook keys, bank credentials and `_FILE` settings are left
  out of that environment. This stops accidental leaks (a plugin logging its environment, say); it
  does not stop a plugin that goes looking for them, as described above.
- It runs from `/` with Python's `-P`, so a stray `.py` file in the data folder is never imported.
- In the server, a plugin that does not answer within 30 seconds is stopped, and the app runs without
  plugins until it restarts. Plugin commands run from the command line have no time limit.
- Plugins are never loaded in a process that holds bank credentials, so never in the sync worker.

The OCR program used for receipts gets the same cleared environment, a 30-second limit, and only
files that start like a PNG, JPEG, HEIC or PDF.

## What leaves your machine

Plainbook has no account and no server of its own. It contacts others only for what you turn on:
bank sync (Plaid or SimpleFIN), reminders (`MONEYHUB_NOTIFIER`) and store logos.

Logo fetching is off unless you set `MONEYHUB_LOGOS=1` and run `moneyhub logos-fetch`. It then
contacts each merchant's website from your bank data, and guesses `<merchant>.com` when no site is
known. Those sites, and anyone watching your network, can see which merchants you use, and a guessed
domain may belong to someone unrelated.

## Files you add

`intake` stores every file it accepts under its SHA-256, so the same file arriving twice is stored
once and a retry reads the stored bytes, never a path. A file is refused when:

- it is over the intake cap (25 MB by default, `MONEYHUB_INTAKE_MAX_MB`);
- its extension is not one of csv, heic, jpeg, jpg, ofx, pdf, png, qfx, txt or zip;
- a PDF, zip or image does not start the way its extension says.

A zip is checked before anything is extracted. These are refused: an absolute or climbing entry
name, a symlink entry, an encrypted entry, more than 500 entries, more than 100 MB uncompressed in
total, any entry over the intake cap, and an entry that compresses more than 100 to 1. A zip inside a
zip is refused, never expanded.

A PDF with more than 500 page markers is refused. This is a rough count of `/Type /Page` markers in
the bytes, not a real page count. The PDF text reader has firmer limits: 25 MB of input, 2 MB
inflated per stream, 10 MB inflated in total, 2,000 streams, 20,000 stream markers and 200 KB of
text. Past any of them the file is refused instead of filling the disk.

The watch folder opens each file with `O_NOFOLLOW` and checks that it is a regular file, so a
symbolic link is never followed. A hard link is an ordinary file, so it is read. Don't let others
write to your watch folder.

### Receipt photos

Receipt photos uploaded to the app are capped at 15 MB and must be a JPEG, PNG, HEIC or PDF whose
first bytes match. JPEGs are rewritten without their EXIF, XMP and IPTC metadata, which is where a
phone puts the location; only the orientation is kept, so the photo stays upright. **PNG, HEIC and
PDF files are stored as sent**, with any location data they carry. Files added through `intake` or
the watch folder are not stripped either.

## Agent access

An agent holds a token, not a password. The raw token starts with `mha_`, is shown once when it is
created and is stored only as its SHA-256 hash, so the app can verify it, expire it and revoke it
but can never read it back. The owner page at `/agents` lists the tokens and revokes them.

Pass the token in `MONEYHUB_AGENT_TOKEN`, or in a private file (`0600` or `0400`) named by
`MONEYHUB_AGENT_TOKEN_FILE`. Never put a token in argv: the CLI refuses any argument containing
`mha_` before it parses anything, and an argv token lands in the shell history and the process
list. Agent routes take a bearer token, not a session cookie.

The token's grant is the whole boundary. Deny by default: a tool the grant does not name is refused
with 403, there is no wildcard scope, and a token can never hold a scope over the tokens, the
grants or the audit log. Account ids come back masked (`****last4`) unless every matching scope
says `full`, and a masked grant cannot filter by account id at all.

Tools that add up the whole household (`safe_to_spend`, `paycheck_plan`) need balances and bills
read with no account or date limits. A narrower grant gets 403, because a total across every account
would show money the grant can't see.

Text that came from a merchant, a note or a label comes back in an `untrusted` field and never in a
structured field, so an agent that copies it into a structured field is the one at fault.

Every call writes one row to a hash-chained audit log, and no column of that row holds a data
value. Each row hashes the one before it, so removing or editing a row breaks the chain and
`/agents` shows it as broken. Rows are kept for `MONEYHUB_AGENT_AUDIT_DAYS` days (365 by default,
0 keeps them forever).

Calls are capped per token by `MONEYHUB_AGENT_RATE` calls a minute (60 by default), shared by the
REST API and MCP. Over the cap returns 429 with `Retry-After`, and the refusal is audited.

An agent cannot read the token list, the grants or the audit log: the owner routes under
`/api/agents/*` need the app's own session cookie, and an agent bearer gets 401 there. Every agent
write returns an undo id: feedback writes are undone with `POST /api/feedback/{id}/undo`, `set_view`
revisions with `POST /api/views/<id>/undo`.

The receipt upload token (`mhr_`) is not an agent token: it covers `POST /api/receipts/upload` only,
capped at 30 uses per day and 10 live tokens.

Do not give an agent your password, PIN, session cookie, bank credentials or a copy of `bank.sqlite`.

## Known limits

Things a self-hoster should know, stated plainly:

- **Backups are not encrypted.** They hold all your financial data, `session.key`, the hashed
  sign-in records and a scrypt verifier of the sign-in password, which someone with a backup can try
  passwords against offline. Encrypt them yourself before they leave the machine.
- **Plugins are fully trusted and can read the app's secrets.** A plugin is not sandboxed: it can
  read and change everything in the data folder, and read the sign-in password and other secrets
  from the running app's environment or `_FILE` settings.
- **A flood of wrong guesses blocks password sign-in from new browsers.** Anyone who can reach the
  sign-in page can keep the whole-install limit tripped for as long as they keep guessing. Browsers
  already signed in, browsers that signed in successfully before (until the next revoke or password
  change) and passkeys are not affected. Limit who can reach the sign-in page if that matters.
- **The agent audit log is tamper-evident, not tamper-proof.** Anyone who can write to the data
  folder can rebuild the chain, and the checkpoint that anchors a pruned prefix is not signed.
- **Passkey ids are sent to anyone who starts a passkey sign-in.** They grant nothing without the
  device.
- **Local-only mode trusts the computer, and must never sit behind a proxy.** With sign-in off or a
  short PIN, every user and program on that computer has full access. The proxy check catches common
  setups, not all of them.
- **The web container can write the bank store's file.** The web process opens `bank.sqlite`
  read-only, but its container mounts the data volume read-write, as every service does.
- **A source not yet set up can be set up by someone else first.** The helper's public key and nonce
  are public by design, so a hijacked signed-in browser, or anything that can write the data folder's
  `link/` (the web, jobs and photo-reader services, and plugins), can set up a source you haven't set up
  yet, for example with their own Plaid keys. They could then read the one-time token of the next bank
  you link through Plaid, which passes through the web process, and exchange it with their own keys.
  Once a source is set up, replacing it needs its current keys. Set up the sources you use, or name them
  in the sync helper's settings.
- **Locking keys in the browser guards against leaks, not against the web process itself.** The
  browser gets the helper's public key from the web process and runs the page that process serves. So
  locking keys keeps them out of what the web process writes or lets slip: the `link/` files, its logs,
  backups, and the jobs and photo-reader containers that share the data folder. A web process, or a
  plugin in the app container, that is actively malicious can serve a page that sends it the keys before
  they are locked, or hand the page a key of its own. Plugins are fully trusted for this reason.
- **The setup code sits in the server log until a password exists.** Anyone who can read the log of a
  fresh server can create its password. Make the password soon after the first start, or set one in the
  settings.
- **The bank-key copy's restore limit resets when the helper restarts.** It is kept in memory. The
  codes are long enough that this doesn't make guessing practical. Anyone who can write `link/` can
  also use the tries up and keep restores refused for a while.
- **The pairing code sits in the sync helper's log.** Each one works for 15 minutes, and the helper prints
  a fresh one whenever a request arrives with an expired code, so anyone who can read that log and write
  `link/` can always get a live one and make a recovery code, the same as the owner.
- **The browser trusts the key in `helper.json`.** Under Compose only the sync service can write it.
  Whoever does manage to replace it gets the keys locked to it from then on: the helper notices on its
  next check and refuses the waiting requests, but by then the keys have been exposed.
- **Without Docker, the web app and the sync helper run as the same user.** The web process, and the
  plugins it runs, can then read `~/.config/plainbook/bank.key` and change `helper.json` and
  `sources.json`. Keeping those outside the data folder protects them from the photo reader and from
  mistakes, not from code running as your user. Docker is the supported way to keep them apart.
- **Bank keys sent from a plain `http://` page pass through the web process once**, in memory, and
  travel the network unencrypted unless something else protects that link. Use HTTPS, `localhost` or
  the command line to avoid both.
- **Plaid's one-time link values pass through your browser and the web process.** The long-lived
  access token does not.
- **Without `MONEYHUB_ORIGINS`, a password-protected install answers any host name.** Sign-in, the
  request token and the origin check still apply. Set it to have host names checked too.
- **Behind a proxy, set the trusted-proxy settings**, or one person's wrong guesses lock password
  sign-in for everyone.
- **Only JPEG receipt uploads are stripped of location data.**
- **Logo fetching tells merchant sites you use them**, if you turn it on.
- **Hard links in the watch folder are read.**

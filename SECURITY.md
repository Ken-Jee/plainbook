# Security

Plainbook runs on your own machine. This page explains how your sign-in, bank keys, files, backups, and AI assistant keys are protected — and where the limits are.

## Report a security problem

Use **Report a vulnerability** on this repository's GitHub **Security** tab. Please do not open a public issue.

Include:
- What an attacker can do and what access they need first (network access, sign-in, an uploaded file).
- Steps to reproduce or a short proof of concept.
- Your version or commit and setup (Docker or direct, reverse proxy or direct, sign-in mode).

Plainbook is volunteer-maintained (best effort, no bug bounty). We read every report, respond as soon as we can, and ship fixes in a new release.

## Supported versions

Only the latest release receives security fixes. Update before you report, if you can.

This document covers the **Rust app** (`plainbook`). The Python package in `moneyhub_oss/` is a test reference copy and optional plugin host — do not run it as your server.

## Summary

- **Sign-in is required** except in local-only mode on one machine (no sign-in or a PIN under 8 characters only answers direct local requests).
- **Passwords are hashed**, and wrong guesses trigger per-address and server-wide delays.
- **Sign-ins use random tokens stored hashed**, expiring after 30 days unused, 90 days total, a password change, or **Sign out everywhere**.
- **Changes must come from Plainbook's own page, so another website can't act for you.** Each one needs a valid sign-in and a per-session request token.
- **Bank keys stay with the sync helper.** The web app won't start if it is given them and never stores keys you type. Your browser locks typed keys first, so they can't leak by accident. That does not stop a web app or plugin that has been taken over (see [Known limits](#known-limits)).
- **Plugins are fully trusted code.** They are not sandboxed and can read app secrets.
- **AI assistants get their own keys.** You choose what each key can see or change. Every call is logged and every change can be undone.
- **Uploaded files and backups are checked** before use. **Backups are not encrypted.**

## Sign-in

If you set no sign-in credential in your environment, `plainbook serve` starts in **first-run** mode (below). Otherwise Plainbook picks a sign-in mode in this order:

1. **Off (`MONEYHUB_NO_AUTH=1`):** allowed only on loopback (`127.0.0.1`, `::1`, or `localhost`). Overrides any password setting.
2. **Password (`MONEYHUB_PASSWORD_HASH` or `MONEYHUB_PASSWORD`):** a hash wins over a plain password. Plain passwords must be at least 8 characters, and the install guide's sample passphrase is rejected. Pre-made hashes cannot be length-checked.
3. **PIN (`MONEYHUB_PIN`):** used only when no password is set. A PIN of 8+ characters works like a password. A shorter PIN is allowed only on loopback and puts Plainbook in local-only mode.

`MONEYHUB_PASSWORD`, `MONEYHUB_PASSWORD_HASH`, and `MONEYHUB_PIN` each have a `_FILE` form. The file must be private (`chmod 600` — not readable by group or others). An empty file counts as unset.

### First run: creating a password in the app

With no sign-in credential configured, the app asks the first visitor to create a password using a one-time **setup code**:

- On startup, Plainbook generates a 12-character code from a 32-symbol alphabet (60 bits) and prints it to the server log. Running `plainbook setup-code` on the server creates a new one and replaces the old. Only its SHA-256 hash is stored, in `<data>/setup-code.json` (`0600`).
- `POST /api/setup` takes the setup code and a new password (8+ characters). Wrong codes are paced at 10 tries per minute per IP (none from localhost) with no lockout, so nobody can lock you out of claiming a fresh server (60 bits cannot be guessed at that pace). Behind a proxy without `MONEYHUB_TRUSTED_PROXY`, all visitors share the proxy's pace; set `MONEYHUB_PASSWORD` instead if that gets in your way.
- The code is compared in constant time (ASCII letters and digits only) and deleted on success. A lock ensures simultaneous requests settle on one password.
- Only a scrypt hash of the password is stored in `hub.sqlite` (`auth.app_password`, same settings as `plainbook passwd-hash`). Creating the password cancels all existing sessions and known devices (the Rust server revokes every session and known device; the Python reference rotates `session.key`). The app then offers to add Face ID or a passkey.
- **Environment settings always win:** once `MONEYHUB_NO_AUTH`, `MONEYHUB_PASSWORD`, `MONEYHUB_PASSWORD_HASH`, or `MONEYHUB_PIN` is set, any app-created password is ignored and no setup code is generated. `plainbook settings import` never imports `auth.` keys.
- **Window of exposure:** until you create a password, the setup code sits in the server log (`docker compose logs app`). Anyone who can read that log can claim the fresh server. Create your password promptly, or set one in your environment.

**Password hashing:** new hashes use scrypt (`N=2^17`, `r=8`, `p=1`) with a random 16-byte salt and constant-time checks. Pre-made hashes (`MONEYHUB_PASSWORD_HASH`) must use at least `N=2^14`, a 16-byte salt, and a 32-byte hash — weaker hashes refuse to start.

### Local-only mode

With sign-in off or a PIN shorter than 8 characters, Plainbook only answers direct requests to `localhost`, `127.0.0.1`, or `[::1]` (with any port):

- **Never put local-only mode behind a proxy, tunnel, or port forward.** Requests containing `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-Server`, `X-Forwarded-Port`, `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP`, or `True-Client-IP` are refused. This catches common setups, **not all**: a proxy that rewrites `Host` to `127.0.0.1` without forwarding headers (such as nginx with a bare `proxy_pass http://127.0.0.1:8151;` and no `proxy_set_header` lines) looks identical to a local request and gets full access.
- Startup fails if `MONEYHUB_ORIGIN` is anything other than `localhost`, `127.0.0.1`, or `[::1]`. In local-only mode, `MONEYHUB_ORIGINS` only lists browser origins for keyed assistant requests and never opens extra host names.
- Requests for any other host name are refused (stopping DNS rebinding from hostile web pages). The host name must be exactly one of those three, optionally with `:port`; anything else after it is refused. Assistant and receipt-upload requests carrying a valid key skip the host check (because the key is verified) but still enforce the proxy check.
- Startup prints a warning. Anyone who can use that computer still has full access — set a password for real data.

`plainbook demo` uses PIN `demo` and is exempt from these rules. It uses made-up data only; never load real financial data into it.

## Sessions

Signing in (with password, PIN, or passkey) issues a fresh random token (`mh2_` + 256 random bits) stored in the `mh_session` cookie. Plainbook stores only its SHA-256 hash in `hub.sqlite`, checks it on every request, and never reuses an old token on sign-in.

A sign-in ends when:
- 30 days pass unused;
- 90 days pass since sign-in;
- you sign out in that browser;
- you tap **Sign out everywhere** or run `plainbook sessions revoke-all`;
- your sign-in credential or mode changes (detected at startup via a saved fingerprint and logged; if you changed your password before upgrading to a version with this check, run `plainbook sessions revoke-all` once).

Ending sign-ins does not revoke passkeys, assistant keys, or receipt upload keys; revoke those separately.

**Cookie flags:** `HttpOnly`, `SameSite=Lax`, `Path=/`, 90-day `Max-Age`. The cookie is also `Secure` when the proxy sends `X-Forwarded-Proto: https`, or when `MONEYHUB_ORIGIN` / `MONEYHUB_ORIGINS` has an `https://` address. Only in the second case does every response also carry `Strict-Transport-Security: max-age=31536000`. Expired sessions and sessions revoked over a day ago are deleted on startup and at most once per day.

### What `session.key` does

`session.key` holds 32 random bytes (`0600`, created on first start). It does **not** sign sessions; it signs the per-session request token (CSRF check) and the known-browser `mh_device` cookie. Deleting `session.key` only makes browsers unknown again — use `plainbook sessions revoke-all` to sign everyone out. It is included in backups (see [Your data on disk](#your-data-on-disk)).

## Wrong passwords

Failed password attempts are tracked in `hub.sqlite` (so restarts do not reset them), counted per IPv4 address or IPv6 `/64` network:

- **Per address:** after 5 wrong tries, that address waits 30 seconds; each extra miss doubles the wait, up to 15 minutes. A correct password clears the count; 1 quiet hour resets it.
- **Whole server:** after 20 misses from any addresses with no 10-minute quiet gap, every password try waits 5 seconds after the last miss.
- **Burst limit:** at most 6 password tries per minute per address (right or wrong), tracked in memory.

These limits also cover the password check before registering a passkey. Passkey sign-in and already-signed-in browsers are unaffected (failed passkey attempts count toward the burst limit).

**A browser you have signed in with before skips the whole-server wait. It never skips its own address's lock.** To keep a distributed guessing flood from locking you out, every successful password sign-in sets an `mh_device` cookie: a random token signed with HMAC under `session.key` (`HttpOnly`, `SameSite=Strict`, `Path=/api`, 400-day `Max-Age`, `Secure` under the same rules as `mh_session`). A valid `mh_device` cookie skips the server-wide 5-second wait, **never** its own IP lockout or burst limit (so a stolen cookie still hits the doubling lock after 5 tries). It is bound to a database token rotated by **Sign out everywhere**, `plainbook sessions revoke-all`, and password changes (signing out in one browser keeps that browser's cookie).

During a guessing flood, a brand-new browser (or one whose cookies were cleared or invalidated) cannot sign in with a password until the flood stops; existing sessions, known browsers, and passkeys keep working. If that matters, restrict access to the sign-in page (VPN, Tailscale, or proxy allow-list).

Behind a reverse proxy, set `MONEYHUB_TRUSTED_PROXY=1` and `MONEYHUB_TRUSTED_PROXY_FROM` (default `127.0.0.1/32,::1/128`) so Plainbook reads the last `X-Forwarded-For` entry; otherwise everyone shares the proxy's lockout. See [Wrong-password lockouts behind a proxy](docs/install.md#wrong-password-lockouts-behind-a-proxy).

## Requests from other websites

Every state-changing browser request requires all three:

1. **A valid sign-in** (`mh_session` cookie).
2. **The request token** in `x-csrf-token` (HMAC-SHA256 of the session token under `session.key`, fetched from `/api/session`).
3. **The origin check:** `Sec-Fetch-Site` must be `same-origin` or `none`; if absent, `Origin` (or `Referer`) must match `Host` or be listed in `MONEYHUB_ORIGINS` (exact origin including scheme). Requests with none of these are refused. Browser receipt uploads also refuse `Sec-Fetch-Site: none`.

`POST /api/login` (which runs before a session exists) accepts CLI requests without `Sec-Fetch-Site`, requires `same-origin`/`none` if `Sec-Fetch-Site` is present, and requires a JSON body. Invalid cross-site or non-JSON sign-ins are rejected before hitting lockout counters.

With sign-in off, no request token is needed, but the origin check and local-only host check still apply.

### Host names and security headers

List every address you open the app at. When `MONEYHUB_ORIGIN` or `MONEYHUB_ORIGINS` is set, browser requests for any host name other than loopback or a configured address are refused in every sign-in mode. Keyed assistant and receipt-upload requests are exempt (their key is verified). `/api/health` is always answered and returns only the asset version.

Responses include `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and a Content Security Policy with `script-src 'self'`, `object-src 'none'`, and `frame-ancestors 'none'` (the `/connect` page also allows Plaid's script from `cdn.plaid.com`). No CORS headers are sent.

## Passkeys

Passkeys are disabled unless both `MONEYHUB_RP_ID` and `MONEYHUB_ORIGIN` (`https://` or `http://localhost`, with `RP_ID` matching the host or parent domain) are set. Implemented with `webauthn-rs`:

- Adding a passkey requires an active sign-in, your password/PIN re-entered within the last 5 minutes, and completion in the same session. Unavailable when sign-in is off.
- Requires device user verification (Face ID, fingerprint, or device PIN).
- Challenges are single-use, expire in 2 minutes, and stay in memory only.
- Starting passkey sign-in is limited to 10 tries/minute per IP.
- Stored in `passkeys.sqlite` and managed via `/api/passkeys` (removal is API-only for now).
- **Note:** starting passkey sign-in returns all registered passkey IDs to any caller so non-discoverable passkeys work. These IDs are opaque and grant nothing without the device.

## What is logged

Plainbook logs to `stderr`:

- **Always:** failed passwords (client IP or IPv6 `/64` and lockout duration — never the password), credential changes that revoke all sessions, local-only startup warnings, and request crashes (method and route pattern).
- **With `MONEYHUB_LOG`:** method and route pattern for every request (IDs replaced with `:id`) plus host-check refusals. Query strings and headers are not logged.
- **Never logged:** other refused requests (origin/CSRF failures), cookies, or request bodies. Assistant requests go to their own activity log (see [Agent access](#agent-access)).

## Your data on disk

The data folder is created `0700`; databases and secret files inside it are `0600`. The Docker image runs non-root. The shipped `compose.yaml` gives every container a read-only root filesystem, drops all capabilities, sets `no-new-privileges`, and separates the web app, sync helper, and background jobs into distinct containers (all mounting the shared data volume read-write).

### Backups

A backup is a `.tar.gz` archive containing a manifest of every file's size and SHA-256 checksum, plus `hub.sqlite` (hashed sessions, hashed assistant keys, and a scrypt password verifier), `bank.sqlite` (bank tokens and app-saved bank keys remain encrypted), `passkeys.sqlite`, `session.key`, bill statements, receipt photos, uploaded files, and the logo cache. It excludes your bank key and `.env` / `.env.sync` files.

- **Backups are not encrypted.** Anyone who obtains a backup can read all of your financial data. Encrypt backups before moving them off your machine.
- **Offline password guessing:** `hub.sqlite` stores a scrypt verifier (`N=2^17`) when you use `MONEYHUB_PASSWORD` or `MONEYHUB_PIN` so startup can detect password changes (with `MONEYHUB_PASSWORD_HASH`, only a SHA-256 of the hash is stored, which cannot test guesses without the hash). Anyone with a backup can try passwords offline against that verifier without hitting lockout limits — use a long passphrase.
- **Use `plainbook restore FILE --reset-access` for recovery.** It ends sessions, forgets known browsers, revokes passkeys, assistant keys and receipt upload keys, removes the in-app password and turns off push subscriptions. It does this before installing the restored databases.
- **Keep the app private.** Turn off `MONEYHUB_NO_AUTH`. Check any password, hash or PIN set on the server and change it if needed. These settings live outside the backup. If none is set, start the app alone and use the new setup code to create a password. Follow the [restore steps](docs/install.md#restore) before restarting jobs or allowing access.
- **Without `--reset-access`**, the backup can bring back an old password and any access you revoked later. Review every session, passkey, assistant key, receipt upload key and push subscription. `plainbook sessions revoke-all` only ends sessions and forgets known browsers.
- **Backup checks** cover file sizes, SHA-256 checksums and the 16 MiB file list limit before publication and on restore. Restore rejects symlinks and unlisted files and checks free space for extraction, installation and rollback. It needs `--force` to replace existing files. Checksums detect damage. They cannot tell you who made a backup.

## Bank keys

Bank tokens and app-entered SimpleFIN/Plaid keys are stored in `bank.sqlite`, encrypted with a Fernet key called the **bank key**. Plain-text tokens are refused with no fallback. Only sync commands (`sync`, `link`, `schedule --jobs sync`, `bank-token`) load the bank key or Plaid/SimpleFIN secrets.

If neither `MONEYHUB_BANK_KEY` nor `MONEYHUB_BANK_KEY_FILE` is set, `plainbook sync --watch` generates a `0600` key on first start at `~/.config/plainbook/bank.key` (under Docker, on the `bank-key` volume mounted only by `sync`). Paths inside the data folder are refused. The app asks you to save a copy, either as a [copy locked by a recovery code](#copies-of-the-bank-key) or with `plainbook bank-key --show` run on the server; the key itself never passes through the web process. The sync helper's heartbeat (`helper.json`) publishes a 12-hex-character SHA-256 fingerprint so the app knows which key you backed up. If the bank key is missing while `bank.sqlite` holds encrypted connections, the sync helper refuses to generate a new key and pauses, refusing every other request meanwhile, until you restore the key file or recover it with a recovery code.

Separation is enforced in code:
- `serve` and `demo` refuse to start if `MONEYHUB_BANK_KEY`, `PLAID_CLIENT_ID`, `PLAID_SECRET`, `MONEYHUB_SIMPLEFIN_ACCESS_URL`, `MONEYHUB_SIMPLEFIN_SETUP_TOKEN`, or any `_FILE` variant is in their environment.
- `bank-key --out` and `MONEYHUB_BANK_KEY_FILE` reject any path inside the data folder (after resolving symlinks).
- The web app opens `bank.sqlite` read-only with a SQLite authorizer that blocks writes and denies reading the encrypted token column and saved bank keys. One exception: when a sync or import was cut off in the middle of a write, the app opens the file once to let SQLite undo that half write.

Under Docker, put bank settings in `.env.sync` (read only by `sync`), never `.env`, which holds the app's settings. Better, give the key as a file: mount `secrets/moneyhub_bank_key` using `compose.bank-key.yaml` (see [docs/bank-and-files.md](docs/bank-and-files.md)). `bank-token` reads from stdin without echoing.

### Copies of the bank key

To survive a reinstall that loses the bank key, you can save a copy locked by a **recovery code**. Face ID and passkeys only sign in — they never lock or unlock bank key copies.

- **Recovery code:** generated in your browser via `crypto.getRandomValues` — 28 characters from a 32-symbol alphabet (140 bits), shown once with a Copy button, sent only after you check **I saved this code**, and never stored. Only one recovery code is active at a time; creating a new one replaces it in the app, but the old code still opens older backups.
- **Transport:** your browser seals `{secret, nonce, ...}` to the sync helper's public key using the same ECDH P-256 + HKDF-SHA256 + AES-256-GCM channel described in [Bank keys typed in the app](#bank-keys-typed-in-the-app). The web server relays only sealed requests (refusing unsealed ones). Nonces are single-use.
- **Pairing code:** because any process that can write `<data>/link/` can seal a request, saving your first recovery code requires the **pairing code** printed only to the sync helper's log (`docker compose logs sync`): 12 characters (60 bits), stored only as SHA-256 in `MONEYHUB_SYNC_STATE_DIR`, valid for 15 minutes, single-use (replaced when missing or expired).
- **Replacing the code:** requires either the current recovery code or the pairing code (if lost). Whether a recovery code exists is tracked in the sync helper's own state file (`pairing.json` in `MONEYHUB_SYNC_STATE_DIR`, outside the data volume, holding a hash of the sealed copy plus an HMAC under the bank key), never trusted from `bank.sqlite`. The current code must unlock that copy, and only that copy counts as saved.
- **Storage:** wrapped via HKDF-SHA256 (random 32-byte salt) + AES-256-GCM bound to the bank key fingerprint, stored in `bank.sqlite` (`key_copies`) so it travels with backups. The web app's read-only SQLite authorizer denies reading the sealed column.
- **When restoring works:** only when the bank key is missing and `bank.sqlite` needs it. If `pairing.json` is still there, the code alone is enough, and the key it opens must be the one that signed `pairing.json` (so a key planted in `bank.sqlite` is refused).
- **When the pairing code is also needed:** if `pairing.json` was lost too (for example, the `bank-key` volume was deleted).
- **What the helper checks and writes:** it checks the fingerprint and that the key opens your stored connections, writes `pairing.json`, then writes the bank key file (`0600`, new file only, outside the data folder). If a later step fails, it exits with status `3` to restart cleanly. The app and the helper log both show the fingerprint, so you can compare it with your saved copy.
- **Rate limit:** every failed copy or restore request counts; 5 failures in 15 minutes block further tries until the window passes (tracked in memory, so restarting resets it).

**What this does not protect against:**
- **A leaked recovery code:** the code plus a backup opens your bank connections. Store it in a password manager, separate from backups.
- **A compromised web server:** it sees any recovery code or pairing code displayed or typed on the page (including a newly generated code). With either code it can unlock the bank key (since it already has `bank.sqlite`) and can save its own code in place of yours so your written code unlocks nothing while the UI says "saved".
- **A replaced recovery code:** replacing a code does not make the old one harmless — the old code still unlocks older backups and older copies of `bank.sqlite`. If a code leaks, generate a new bank key.
- **Denial of service by anything that can write `<data>/link/` or the data volume:** it can burn the 5 restore attempts or delete the sealed copy (blocking recovery, not exposing the key).
- **Write access to `MONEYHUB_SYNC_STATE_DIR`:** under Docker only `sync` can write it; without Docker any process running as your user can alter `pairing.json` (caught by its HMAC while the bank key is present).

### Bank keys typed in the app

Keys entered on **Connections** (SimpleFIN setup token or Plaid Client ID/Secret) go straight to the sync helper without being stored by the web app:

- The sync helper keeps a P-256 key pair, stored encrypted with the bank key, and writes its public key, a fresh nonce, and a heartbeat to `helper.json` in `MONEYHUB_HELPER_DIR` every 30 seconds. Under Docker that is the `helper` volume, read-write only in `sync` (read-only in `app`), so no other service can put a key of its own there. Without Docker it is `~/.config/plainbook/helper` (see [Known limits](#known-limits)). Before handling any setup request, the helper confirms `helper.json` still carries its own public key; if changed, it refuses waiting requests and republishes. The app only offers key entry while the heartbeat is under 90 seconds old.
- The app trusts nothing else in `helper.json`: the `bank-key --show` command is chosen from two hardcoded strings (based on a boolean `docker` flag), and the fingerprint must be 12 hex characters.
- **Over HTTPS or `localhost`:** the browser fetches the public key and nonce and locks the keys + nonce with WebCrypto (fresh ECDH P-256 key, HKDF-SHA256 salted with both public keys, AES-256-GCM). The web server checks shape and size (≤4 KB) and writes `link/setup-<id>.json` (`0600`) without being able to open it.
- **Over plain `http://`:** browsers disable WebCrypto, so the app asks first. If you choose server sealing, the web process seals the keys in memory on arrival and stores no plain copy (they live in memory for that one request). Otherwise use the command line.
- The sync helper decrypts the blob, requires an unused nonce published within the last 10 minutes (stopping replays), verifies the keys (claiming SimpleFIN tokens immediately), and stores them encrypted in `source_settings` with each row's name bound inside the encryption, so a record copied over another one is refused. Only the pass/fail result goes to `link/setup-<id>.result.json` (deleted once read or after 10 minutes); keys are never returned.
- **Limits:** at most 4 requests handled per tick and 8 queued (`429`). Both sides read only ordinary files of 64 KB or less. They never follow links or wait on a pipe.
- **Replacing saved keys:** requires the current setup token or Plaid secret, verified against an HMAC keyed with the bank key in `sources.json` inside `MONEYHUB_SYNC_STATE_DIR` (not `bank.sqlite`, so editing `bank.sqlite` does not clear it). Run `plainbook bank-settings --forget` on the sync side if the current keys are lost.
- **Server settings override:** if `MONEYHUB_BANK_SOURCE` or env credentials configure a source, the app shows **Set by server settings** and refuses changes.
- Key submission requires sign-in, request token, origin check, and a 64 KB request limit.

### Linking a bank with Plaid

Linking through Plaid passes short-lived values through your browser and the web app: the web app writes a link request, the sync helper gets a Plaid `link_token`, your browser opens Plaid's window and returns Plaid's one-time `public_token` to the web app (saved `0600` in `link/result.json`), and the sync helper exchanges it for the long-lived access token and stores it encrypted. The Plaid access token, Plaid secret, and SimpleFIN URL never reach the browser or web app. Leftover result files are cleaned on expiry and startup.

`plainbook link --page` serves Plaid's link window over plain HTTP on loopback only unless `--lan` is passed (which prints a warning).

**Network rules:** Plaid calls only contact Plaid's official HTTPS hosts with redirects and proxies disabled. SimpleFIN, Plaid, and logo fetches refuse loopback, private, link-local and other non-public addresses, checked on the actual connected IP. Bank responses are capped at 10 MB.

**Test exception:** setting `MONEYHUB_TEST_LOOPBACK_BANKS=1` allows plain `http://` SimpleFIN to loopback and `MONEYHUB_TEST_PLAID_URL` to a local sandbox test server. Release builds refuse both without that flag (never set it in production); debug `cargo build` binaries allow them for local tests.

## Plugins and photo reader (OCR)

**A plugin is fully trusted code and can read all app secrets.** Plugins are not sandboxed: they run as the same user as the web app and can read/write the entire data folder (`hub.sqlite`, `session.key`, receipts), read any `_FILE` secret, and read the web app's environment (including `MONEYHUB_PASSWORD`) via `/proc`. Only install plugins you would run yourself.

What the plugin host limits (to prevent accidental leaks, not malicious plugins):
- Starts with a cleared environment keeping only `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`, `TMPDIR`, Python settings, and non-secret `MONEYHUB_*` variables (leaving out sign-in passwords/hashes/PINs, assistant/push/webhook keys, bank keys, and `*_FILE` vars).
- Runs from `/` with `python -P` so stray `.py` files in the working or data folder are never imported.
- Stops server plugin handlers after 30 seconds and keeps Plainbook running without plugins until restart (CLI plugin commands have no timeout).
- Never loads plugins in the sync helper or any process holding bank credentials.

The receipt OCR tool runs with the same cleared environment, a 30-second timeout, and only receives files whose magic bytes match PNG, JPEG, HEIC, or PDF.

## What leaves your machine

Plainbook has no cloud account or server. Outbound traffic only happens for features you enable: bank sync (Plaid or SimpleFIN), reminders (`MONEYHUB_NOTIFIER`), and opt-in store logo downloads.

Logo downloads are off unless you set `MONEYHUB_LOGOS=1` and run `plainbook logos-fetch`. It contacts merchant websites from your transactions and guesses `<merchant>.com` when unknown — revealing which merchants you use to those sites and network observers (and a guessed domain may belong to someone else).

## Files you add

`intake` stores accepted files by SHA-256 hash (deduplicated; retries read stored bytes, never re-open paths). Files are rejected if:
- larger than `MONEYHUB_INTAKE_MAX_MB` (25 MB default);
- extension is not `csv`, `heic`, `jpeg`, `jpg`, `ofx`, `pdf`, `png`, `qfx`, `txt`, or `zip`;
- a PDF, zip, or image's leading bytes do not match its extension.

**Zip safety (checked before extraction):** refuses absolute or `..` paths, symlinks, encrypted entries, >500 entries, >100 MB total uncompressed, any entry over the intake cap, compression ratios >100:1, and zips inside zips.

**PDF safety:** refuses files with >500 `/Type /Page` markers (rough byte-level count). The text extractor also caps input at 25 MB, 2 MB inflated per stream, 10 MB total inflated, 2,000 streams, 20,000 stream markers, and 200 KB of extracted text.

**Watch folder:** opens files with `O_NOFOLLOW` and checks they are regular files (never follows symlinks). Hard links are regular files and **are** read — keep your watch folder private.

### Receipt photos

Web receipt uploads are capped at 15 MB and verified by magic bytes (JPEG, PNG, HEIC, PDF). Uploaded JPEGs are rewritten without EXIF, XMP, or IPTC metadata (stripping camera location, device, and time while keeping orientation). **PNG, HEIC, PDF, and files added via `intake` or `--watch` are stored as sent**, including any embedded location metadata.

## Agent access

AI assistants use scoped **assistant keys**, never your password:

- Raw keys start with `mha_`, display once on creation, and are stored only as SHA-256 hashes. Manage and revoke them at `/agents`.
- Supply keys via `MONEYHUB_AGENT_TOKEN` or a private (`0600`/`0400`) file in `MONEYHUB_AGENT_TOKEN_FILE` — never in command-line arguments (the CLI rejects any argument containing `mha_`). Agent routes accept bearer tokens only, never session cookies.
- **Deny by default:** no wildcard permissions; calling an unpermitted tool returns `403`. Assistant keys can never access keys, permissions, or the activity log.
- **Masked account IDs:** returned as `****1234` unless every matching scope specifies `redaction: "full"`. Masked keys cannot filter by account ID.
- **Whole-household totals:** `safe_to_spend` and `paycheck_plan` require unrestricted read access to balances and bills (`403` for account- or date-limited keys, so totals never leak hidden accounts).
- **Untrusted text separation:** merchant names, notes, and labels return inside an `untrusted` object so assistants can distinguish them from trusted structured fields.
- **Hash-chained activity log:** every call logs one row without financial data values, chaining each row's hash to the previous row. Edits or deletions break verification on `/agents`. Retained for `MONEYHUB_AGENT_AUDIT_DAYS` days (365 default, `0` forever).
- **Rate limit:** `MONEYHUB_AGENT_RATE` calls/minute per key (60 default), shared across REST and MCP. Exceeding it returns `429` with `Retry-After` and logs the refusal.
- **Owner-only admin routes:** `/api/agents/*` require the app session cookie (bearer keys get `401`). Every assistant write returns an undo ID (`POST /api/feedback/{id}/undo` or `POST /api/views/<id>/undo`).
- **Receipt upload keys (`mhr_`):** separate from assistant keys; only allow `POST /api/receipts/upload`, capped at 30 uploads/day and 10 active keys.

Never give an AI assistant your sign-in password, PIN, session cookie, bank keys, or a copy of `bank.sqlite`.

## Known limits

What every self-hoster should know:

- **Backups are not encrypted.** They contain all financial data, `session.key`, hashed sessions, and a scrypt password verifier (allowing offline guessing). Encrypt backups before copying them off-machine.
- **Plugins are fully trusted and can read app secrets.** They are not sandboxed and can read/write the data folder, `_FILE` secrets, and the app's environment via `/proc`.
- **A distributed guessing flood can block password sign-in from new browsers.** Existing sessions, known browsers (until revoke/password change), and passkeys keep working. Restrict sign-in access (VPN/Tailscale/allow-list) if needed.
- **The assistant activity log is tamper-evident, not tamper-proof.** Anyone who can write the data folder can rebuild the hash chain, and the pruning checkpoint is not signed.
- **Passkey IDs are sent to anyone who starts passkey sign-in.** They grant nothing without the device.
- **Local-only mode trusts the whole computer and must never sit behind a proxy.** Every local user/program has full access, and proxy header checks cannot catch a proxy that rewrites `Host` to `127.0.0.1` without forwarding headers.
- **The web container can write `bank.sqlite` on disk.** The web process opens it read-only, but all containers mount the shared data volume read-write.
- **An unconfigured bank source can be set up first by an attacker.** Because the sync helper's public key and nonce are public, a hijacked signed-in browser or anything that can write `<data>/link/` (web, jobs, OCR, plugins) could configure an unused source (e.g. with their own Plaid keys) and capture the one-time token of your next Plaid link. Once configured, replacing keys requires the current keys. Configure the sources you use or set them in `.env.sync`.
- **Browser-side key locking prevents leaks, not a hostile web app or plugin.** The browser gets the page and helper public key from the web server, so locking keeps keys out of `link/` files, logs, backups, jobs, and OCR, but an actively compromised web app or plugin could capture keys before locking or swap the public key.
- **The setup code sits in the server log until a password is created.** Create your password right away, or set one in your environment.
- **The bank-key restore rate limit resets if the sync helper restarts** (it lives in memory; codes are 140 bits so guessing stays impractical). Anything that can write `<data>/link/` can also exhaust the 5 tries and delay restores.
- **The pairing code sits in the sync helper's log.** Valid 15 minutes and regenerated on expired attempts, so anyone who can both read that log and write `<data>/link/` can create a recovery code just like the owner.
- **The browser trusts the public key in `helper.json`.** Under Docker only `sync` can write it; if compromised, keys submitted before the helper's next check would be exposed (the helper detects tampering on its next tick and refuses waiting requests).
- **Without Docker, the web app and sync helper run as the same OS user.** The web process and plugins can read `~/.config/plainbook/bank.key` and modify `helper.json` and `sources.json`. Keeping them outside the data folder prevents accidents and OCR access, not malicious same-user code. Docker is the supported isolation boundary.
- **Keys entered over plain `http://` pass through the web server's memory once** and travel unencrypted over the network unless another layer (like a VPN) encrypts it. Use HTTPS, `localhost`, or the CLI instead.
- **Plaid's short-lived link values pass through your browser and web app** (the long-lived access token does not).
- **Without `MONEYHUB_ORIGINS`, a password-protected install answers any host name** (sign-in, request token, and origin checks still apply). Set it to enforce host names too.
- **Behind a proxy, configure trusted-proxy settings** or one visitor's wrong passwords can lock out everyone.
- **Only JPEG receipt uploads have location metadata stripped.**
- **Logo fetching reveals your merchants to their websites** if you turn it on.
- **Hard links in the intake watch folder are read.**

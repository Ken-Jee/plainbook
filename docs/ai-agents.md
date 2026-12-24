# AI assistants

Plainbook has no AI built in. Instead, you can connect an AI assistant you already use (such as Claude, ChatGPT, or Cursor) with an **assistant key** that you control and can turn off at any time.

**Assistants cannot move money.** No assistant key can pay bills, transfer funds, or read your bank password. Every request is recorded in the activity log, and every change an assistant makes can be undone.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/agents-dark.png">
  <img alt="The AI assistants page: a note that assistants can't move money, then a new key with a name and a choice of Read only, Can sort and add notes, or Custom" src="images/agents-light.png" width="420">
</picture>

## 1. Make an assistant key

1. Open **More › AI assistants** (or go straight to `/agents`).
2. Give the key a name (for example, `Claude on my laptop`).
3. Choose what this assistant can do:
   - **Read only:** see accounts, balances, spending, bills, and paychecks.
   - **Can sort and add notes:** read all of the above, plus change categories and add notes and sorting rules.
   - **Custom:** pick each permission yourself.
4. Pick when the key expires, then tap **Create key**.
5. Save the key right away — it is only shown once. The page also gives you ready-to-paste setup snippets filled in with your server address.

To turn off a key later, tap **Revoke** on the same page. An assistant key only works on the assistant API: it cannot open the app, view or manage other keys, or read the activity log.

## 2. Connect your assistant

### Most apps: MCP over HTTP

Plainbook serves MCP at `/mcp` on the same address you open in your browser (for example, `http://127.0.0.1:8151/mcp` on this computer).

Paste this into your app's MCP settings (such as `.mcp.json` for Claude Code or `~/.cursor/mcp.json` for Cursor):

```json
{
  "mcpServers": {
    "plainbook": {
      "type": "http",
      "url": "http://127.0.0.1:8151/mcp",
      "headers": {
        "Authorization": "Bearer mha_your_key"
      }
    }
  }
}
```

In Claude Code, you can add it in one command:

```sh
claude mcp add --transport http plainbook http://127.0.0.1:8151/mcp \
  --header "Authorization: Bearer mha_your_key"
```

The assistant must be able to reach that address. `127.0.0.1` works for apps on the same computer. For apps on another device, use your HTTPS address (see [Reach it from your phone](install.md#reach-it-from-your-phone)).

### Local apps without Docker: MCP over stdio

If Plainbook is installed directly on this computer (not in Docker), an app can run `plainbook` itself. First save your key in a private file (`chmod 600 /path/to/plainbook-key`), then add:

```json
{
  "mcpServers": {
    "plainbook": {
      "command": "plainbook",
      "args": ["mcp", "--stdio"],
      "env": {
        "MONEYHUB_DATA_DIR": "/path/to/data",
        "MONEYHUB_AGENT_TOKEN_FILE": "/path/to/plainbook-key"
      }
    }
  }
}
```

Pass the key in `MONEYHUB_AGENT_TOKEN` or `MONEYHUB_AGENT_TOKEN_FILE` — never on the command line (the CLI refuses arguments containing `mha_`). Set `MONEYHUB_DATA_DIR` to the same data folder the app uses.

**Using the demo?** `plainbook demo` puts its data in `<data folder>/demo`, so point `MONEYHUB_DATA_DIR` at `<data folder>/demo`. The installer's `plainbook demo` deletes its data when it stops, so use its web address instead.

### Direct web API

Every API call sends your assistant key in the `Authorization: Bearer <key>` header:

```sh
curl -fsS -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  http://127.0.0.1:8151/api/agent/v1/tools

curl -fsS -X POST -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{}' \
  http://127.0.0.1:8151/api/agent/v1/call/safe_to_spend
```

| Endpoint | What it does |
|---|---|
| `GET /api/agent/v1/tools` | Lists the tools this key is allowed to use |
| `POST /api/agent/v1/call/<tool>` | Runs one tool with a JSON body |
| `GET /api/agent/v1/openapi.json` | Returns the full OpenAPI schema |
| `POST /mcp` | Runs the same tools over MCP (JSON-RPC) |

## What an assistant can do

A key starts with no access. Anything outside its permissions is refused (`403`) and logged.

| Permission | Tools |
|---|---|
| See accounts | `list_accounts` |
| See balances | `get_balances` |
| See transactions and spending | `search_transactions`, `spending_summary` |
| Change categories, add notes and sorting rules | `categorize_transaction`, `add_note`, `add_rule` |
| See bills and paychecks | `list_bills`, `list_subscriptions` |
| See bills and paychecks, plus balances | `safe_to_spend`, `paycheck_plan` |
| See custom pages | `get_view`, `render_view_data` |
| Build custom pages | `set_view` |

Write access does not include read access: a Custom key that changes categories also needs permission to see transactions.

### Safe to spend and paychecks

- `safe_to_spend` returns the exact number shown on Home's **This paycheck** card: available checking balance minus bills due before your next payday, along with each bill and your next payday.
- `paycheck_plan` returns the **Bills › Paychecks** plan: this paycheck, upcoming paydays, which bills each covers, and what is left.

Because both tools total all accounts and bills, they require read access to balances and bills across every account and date. **Read only** and **Can sort and add notes** include this. Keys restricted to specific accounts or dates are refused (`403`) so totals cannot leak hidden accounts.

### Spending, bills and subscriptions

These use the app's own figures, so an assistant, `plainbook short` and custom pages agree with the screens.

- `spending_summary` matches **Spending**: `total_cents` is after refunds, and a category can be below zero. `income_cents` counts income only. Card payments, transfers and ignored charges are in neither.
- `list_bills` and `list_subscriptions` match **Bills**, with the ones you added by hand. A subscription the bank doesn't show has a `series_key` that starts with `bill:`, and fields you did not fill in are null.
- Totals leave out accounts that are not in US dollars, as the app does; `accounts_left_out` in `spending_summary` says how many. `search_transactions` still lists them, with their `currency`.
- A key limited to some accounts or dates gets totals for those only. Cash you added counts only for keys that see all accounts.

### Sorting charges

Plainbook sorts common stores automatically ([how sorting works](bank-and-files.md#how-charges-get-sorted)). With **Can sort and add notes**, an assistant can sort the rest:

- `categorize_transaction` sets the category on one charge (or all charges from that store).
- `add_note` saves a note on one charge.
- `add_rule` creates a rule for matching past and future charges.

These changes count as your own rules, so the bank and built-in list will never overwrite them.

## Safety rails

- **Masked account IDs:** account IDs return as `****1234` (with `-2`, `-3` if two accounts share the last four digits) unless you explicitly allow full IDs. A masked key cannot filter by account ID.
- **Activity log:** every call appears under **Activity log** on `/agents`. Each log entry hashes the one before it, so any edit or deletion shows as **log was changed**. Entries are kept for 365 days by default (`MONEYHUB_AGENT_AUDIT_DAYS`).
- **Undo every change:** undo from **Activity log** on `/agents`, inside the app, via `POST /api/feedback/{id}/undo`, or via `POST /api/views/<id>/undo` for custom pages.
- **Rate limit:** 60 calls per minute per key (`MONEYHUB_AGENT_RATE`).
- **Untrusted text kept separate:** store names, notes, and labels are returned inside an `untrusted` field so assistants do not confuse bank text with trusted data.

## Advanced

### Limit a key to specific accounts or dates

While signed in to Plainbook, call `POST /api/agents/tokens` to restrict a key by account or date range, or allow full account IDs:

```json
{
  "label": "May only",
  "ttl_days": 30,
  "scopes": [
    {
      "data_type": "transactions",
      "mode": "read",
      "accounts": [],
      "date_from": "2026-05-01",
      "date_to": "2026-05-31",
      "redaction": "full"
    }
  ]
}
```

| Field | Values |
|---|---|
| `data_type` | `accounts`, `balances`, `transactions`, `bills`, `views`, or `widgets` |
| `mode` | `read` or `write` |
| `accounts` | List of account IDs; `[]` means all accounts |
| `date_from`, `date_to` | `YYYY-MM-DD` |
| `redaction` | `masked` (default) or `full` |
| `ttl_days` | `1` to `3650`, or `null` for no expiry |

### Custom pages

A custom page is a saved set of cards built from your numbers (a stat, list, table, bar or line chart, calendar, or note). Open them from **Settings › Custom pages**. Each card only shows what the assistant key is allowed to read.

```sh
curl -fsS -X POST -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"id":"home"}' \
  http://127.0.0.1:8151/api/agent/v1/call/get_view
```

- `get_view` reads the saved layout (plain data, never HTML).
- `set_view` validates and saves a new version, returning an undo ID.
- `render_view_data` runs every card's query and returns the numbers.

Every save creates a new version: **Undo** steps back one version, and **Reset** restores the built-in default. Custom pages do not replace the Home screen yet.

For technical security details on assistant keys, see [SECURITY.md](../SECURITY.md#agent-access).

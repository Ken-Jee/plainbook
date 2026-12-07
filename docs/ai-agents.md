# AI assistants

Plainbook has no AI inside. It lets an AI assistant you already use (an "agent") look at your money,
or tidy it up, with a key you create and can take back at any time.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/agents-dark.png">
  <img alt="The Agent access page: a label, an expiry, and read or write boxes for accounts, balances, transactions and bills" src="images/agents-light.png" width="420">
</picture>

## Make a key

1. Tap the **as of** time at the top of any screen to open **Data and settings**, then
   **Agent access** (or go straight to `/agents`).
2. Give the key a name and an expiry, and tick what it may **read** and what it may **write**.
3. Press **Create token** and copy the key. It is shown once and never again.

Revoke a key on the same page. A key only works on the assistant API: it can't open the app, and it
can't see or change other keys or the log.

## What a key can do

Nothing, until you allow it. Asking for anything outside the key is refused and logged.

| Data | Read | Write |
|---|---|---|
| Accounts and balances | list accounts and balances | |
| Transactions | search them, newest first; spend and income by category | change a category, add a note, add a rule for future charges |
| Bills | upcoming bills and subscriptions | |
| Views | read a saved page of cards | save a new version of it |

Writing doesn't include reading: tick both if the assistant needs both.

### More control

The page covers the common case. While signed in to the app, `POST /api/agents/tokens` also lets a
key use views, see only some accounts or dates, or see full account IDs:

```json
{"label": "views helper", "ttl_days": 30, "scopes": [
  {"data_type": "views", "mode": "read"},
  {"data_type": "transactions", "mode": "read", "accounts": [],
   "date_from": "2026-01-01", "redaction": "full"}
]}
```

| Field | Values |
|---|---|
| `data_type` | `accounts`, `balances`, `transactions`, `bills`, `views` |
| `mode` | `read` or `write` |
| `accounts` | account IDs; empty means all of them |
| `date_from`, `date_to` | `YYYY-MM-DD` |
| `redaction` | `masked` (the default) or `full` |
| `ttl_days` | 1 to 3650, or `null` for no expiry |

## Safety rails

- **Masked by default.** Account IDs come back as `****1234` unless you allow full ones.
- **Logged.** Every request adds a line to a log at the bottom of the Agent access page. Each line is
  chained to the one before it, so an edited or deleted line shows as a break. Lines are kept for a
  year (`MONEYHUB_AGENT_AUDIT_DAYS`).
- **Undo.** Every change an assistant makes can be undone: from the app, or with
  `POST /api/feedback/{id}/undo`, or `POST /api/views/<id>/undo` for views.
- **Slowed down.** Each key may make 60 calls a minute (`MONEYHUB_AGENT_RATE`).
- **Outside text is kept apart.** Text that came from a store, a note or a label comes back in a
  separate `untrusted` field, so the assistant can tell it from real data.

## Connect an assistant

### MCP (for apps that support it)

Save the key in a file only you can read, then add Plainbook to your app's MCP settings:

```json
{
  "mcpServers": {
    "moneyhub": {
      "command": "moneyhub",
      "args": ["mcp", "--stdio"],
      "env": {"MONEYHUB_DATA_DIR": "/path/to/data", "MONEYHUB_AGENT_TOKEN_FILE": "/path/to/token"}
    }
  }
}
```

The key comes from `MONEYHUB_AGENT_TOKEN` or the file named by `MONEYHUB_AGENT_TOKEN_FILE`, never
from the command line. The app also serves MCP over HTTP at `POST /mcp`.

### Web API

Every call carries the key as `Authorization: Bearer <key>`:

```sh
curl -fsS -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  http://127.0.0.1:8151/api/agent/v1/tools
curl -fsS -X POST -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"period":"last_30_days"}' \
  http://127.0.0.1:8151/api/agent/v1/call/spending_summary
```

| Endpoint | What it does |
|---|---|
| `GET /api/agent/v1/tools` | The tools this key may use |
| `POST /api/agent/v1/call/<tool>` | Run one tool |
| `GET /api/agent/v1/openapi.json` | The OpenAPI description |

The tools are `list_accounts`, `get_balances`, `search_transactions`, `list_bills`,
`list_subscriptions`, `spending_summary`, `categorize_transaction`, `add_note`, `add_rule`,
`get_view`, `set_view` and `render_view_data`.

## Views: pages an assistant builds for you

A view is a saved page of cards built from your own numbers: a number, a list, a table, a bar or line
chart, a calendar or a note. Open one from **Data and settings › Views**. When an assistant reads a view, each card shows only
what that assistant's key can see.

```sh
curl -fsS -X POST -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"id":"home"}' \
  http://127.0.0.1:8151/api/agent/v1/call/get_view
```

`get_view` reads a page, `set_view` checks and saves a new version, and `render_view_data` returns the
numbers behind every card. Every save is a new version: undo steps back one, and reset returns to the
built-in page. Views don't replace the dashboard yet: it still has cards a view can't make, such as
safe to spend.

More detail on how keys are checked and stored is in [SECURITY.md](../SECURITY.md#agent-access).

# AI assistants

Plainbook has no AI inside. It lets an AI assistant you already use (Claude, ChatGPT, Cursor and the
like) look at your money, or tidy it up, with a key you make and can turn off at any time.

**Assistants can't move money.** No key can pay, transfer, or see your bank password. Everything a
key asks for is logged, and every change it makes can be undone.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/agents-dark.png">
  <img alt="The AI assistants page: a note that assistants can't move money, then a new key with a name and a choice of Read only, Can sort and add notes, or Custom" src="images/agents-light.png" width="420">
</picture>

## 1. Make a key

1. Open **AI assistants** from the More menu, or go straight to `/agents`.
2. Give the key a name, like the assistant that will use it.
3. Pick what it can do:
   - **Read only:** can see balances, spending and bills.
   - **Can sort and add notes:** also changes categories and adds notes and sorting rules.
   - **Custom:** pick each permission yourself.
4. Press **Create key**. The page shows the key once, with setup ready to copy for your address.
   Save it now: it is never shown again.

Turn a key off with **Revoke** on the same page. A key only works on the assistant API: it can't open
the app, and it can't see or change other keys or the log.

## 2. Connect your assistant

### Most apps: MCP over HTTP (Docker and every install)

Plainbook serves MCP at `/mcp` on the address you open it at. With the Docker install that is
`http://127.0.0.1:8151/mcp` on the same computer. Add it to your app's MCP settings with the key as a
header. The page fills this in for you:

```json
{
  "mcpServers": {
    "plainbook": {
      "type": "http",
      "url": "http://127.0.0.1:8151/mcp",
      "headers": {"Authorization": "Bearer mha_your_key"}
    }
  }
}
```

This shape works in Claude Code (`.mcp.json`), Cursor (`~/.cursor/mcp.json`) and other apps that take
an MCP server by URL. In Claude Code you can also run:

```sh
claude mcp add --transport http plainbook http://127.0.0.1:8151/mcp \
  --header "Authorization: Bearer mha_your_key"
```

The assistant app must be able to reach that address. `127.0.0.1` works for an app on the same
computer. For an app on another device, use the address from
[Reach it from your phone](install.md#reach-it-from-your-phone).

### A local app: MCP over stdio (installed without Docker)

If Plainbook is installed on this computer as the `moneyhub` program, an app can start it directly.
Save the key in a file only you can read (`chmod 600`), then:

```json
{
  "mcpServers": {
    "plainbook": {
      "command": "moneyhub",
      "args": ["mcp", "--stdio"],
      "env": {"MONEYHUB_DATA_DIR": "/path/to/data", "MONEYHUB_AGENT_TOKEN_FILE": "/path/to/key"}
    }
  }
}
```

The key comes from `MONEYHUB_AGENT_TOKEN` or the file named by `MONEYHUB_AGENT_TOKEN_FILE`, never
from the command line. `MONEYHUB_DATA_DIR` must be the folder the app uses.

**The demo is one folder down.** `moneyhub demo` keeps its data in `<data folder>/demo`, so a key made
in the demo needs `MONEYHUB_DATA_DIR=<data folder>/demo`. If you point at the outer folder,
`mcp --stdio` says so.

### The web API

Every call carries the key as `Authorization: Bearer <key>`:

```sh
curl -fsS -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  http://127.0.0.1:8151/api/agent/v1/tools
curl -fsS -X POST -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{}' \
  http://127.0.0.1:8151/api/agent/v1/call/safe_to_spend
```

| Endpoint | What it does |
|---|---|
| `GET /api/agent/v1/tools` | The tools this key may use |
| `POST /api/agent/v1/call/<tool>` | Run one tool |
| `GET /api/agent/v1/openapi.json` | The OpenAPI description |
| `POST /mcp` | The same tools over MCP (JSON-RPC) |

## What a key can do

Nothing, until you allow it. Asking for anything outside the key is refused and logged.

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

Changing doesn't include seeing: a Custom key that changes categories needs to see transactions too.

### "What can I spend until payday?"

`safe_to_spend` returns the same figure as the app's **This paycheck** card: what's available on
checking, minus every bill due before the next payday, with each bill and when the next payday is.
`paycheck_plan` returns the **Paychecks** tab: this paycheck, then each coming payday's pay, the bills
it covers and what is left.

Both add up every account and every bill, so they need balances and bills on every account and date.
Read only and Can sort and add notes both include that. A key limited to some accounts or dates is
refused, because the totals would show money it can't see.

### Sorting

Plainbook sorts what it can by itself ([how](bank-and-files.md#how-charges-get-sorted)). With
**Can sort and add notes**, an assistant can sort the rest: `categorize_transaction` sets one charge
and `add_rule` covers every charge that matches. Both count as your own changes, so the bank's category
and the built-in list never override them.

### Narrower keys

While signed in to the app, `POST /api/agents/tokens` can also limit a key to some accounts or dates,
or let it see full account IDs:

```json
{"label": "May only", "ttl_days": 30, "scopes": [
  {"data_type": "transactions", "mode": "read", "accounts": [],
   "date_from": "2026-05-01", "date_to": "2026-05-31", "redaction": "full"}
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

- **Masked by default.** Account IDs come back as `****1234` (with `-2`, `-3` when two accounts end
  alike) unless you allow full ones. A masked key can't filter by account.
- **Logged.** Every request adds a line to **Activity** on the AI assistants page. Each line is chained
  to the one before it, so an edited or deleted line shows as **log was changed**. Lines are kept for
  a year (`MONEYHUB_AGENT_AUDIT_DAYS`).
- **Undo.** Every change an assistant makes can be undone: with **Undo** in Activity, from the app,
  with `POST /api/feedback/{id}/undo`, or `POST /api/views/<id>/undo` for custom pages.
- **Slowed down.** Each key may make 60 calls a minute (`MONEYHUB_AGENT_RATE`).
- **Outside text is kept apart.** Text that came from a store, a note or a label comes back in a
  separate `untrusted` field, so the assistant can tell it from real data.

## Custom pages an assistant builds for you

A view is a saved page of cards built from your own numbers: a number, a list, a table, a bar or line
chart, a calendar or a note. Open one from **Views** in the app's settings. When an assistant reads a view, each card
shows only what that assistant's key can see.

```sh
curl -fsS -X POST -H "Authorization: Bearer $MONEYHUB_AGENT_TOKEN" \
  -H 'Content-Type: application/json' -d '{"id":"home"}' \
  http://127.0.0.1:8151/api/agent/v1/call/get_view
```

`get_view` reads a page, `set_view` checks and saves a new version, and `render_view_data` returns the
numbers behind every card. Every save is a new version: undo steps back one, and reset returns to the
built-in page. Views don't replace the dashboard yet: it still has cards a view can't make.

More detail on how keys are checked and stored is in [SECURITY.md](../SECURITY.md#agent-access).

# Manual valuations

In More, use Add asset or Add debt, enter a name, custom category, value and date, then Save. Tap an item to edit its details, add a dated value or delete it. Dates cannot be in the future. The latest dated value is used in totals; entering an older value adds history without replacing the current value. Saving again for the same date corrects that date's value.

A manual debt can link to an existing credit or loan account. Choose by account identity, including the mask or ID shown in the picker. Its linked account balance is counted once, and the manual value remains on file. Names do not establish identity. If a linked account disappears, the manual value counts again. Only one manual debt can link to each account. Assets are manual and counted separately; do not enter an asset already represented by a linked investment account.

Use Save valuation to preserve today's values on file, including each manual value's date and the linked account details. This does not sync the bank. Saved valuations remain unchanged after later edits or deletion. They are distinct from estimated cash/card history. There is no automatic snapshot schedule or historical bank-balance backfill.

Authenticated JSON endpoints, using the app's existing session and origin checks:

| Method | Path | Result |
|---|---|---|
| POST | `/api/manual-assets` or `/api/manual-debts` | Create, returning `id` (201) |
| PUT | `/api/manual-assets/{id}` or `/api/manual-debts/{id}` | Save details and dated value (200) |
| DELETE | Either item path | Delete item and its manual history, preserving saved valuations |
| POST | `/api/valuations/snapshots` | Save current valuation (201) |
| GET | `/api/accounts` | Totals, `manual_assets`, `manual_debts`, `manual_history`, `valuation_snapshots` |

Create/PUT body: `name`, `category` (1–200 characters), `balance_cents` (integer 0–10^13), `balance_as_of` (YYYY-MM-DD), and optional nullable `linked_account_id` for debts. PUT requires the full body. Invalid input returns 400, unknown items 404, duplicate linked identity 409. No bank account is modified.


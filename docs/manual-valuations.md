# Net worth and manual items

Track things you own (like a car or home) or owe (like a personal loan) that are not in a connected bank account, and save snapshots of your net worth over time.

## Add a manual asset or debt

1. Open **More › Net worth** and tap **+**.
2. Choose **Add asset** or **Add debt**.
3. Enter a name, category, dollar value, and date (today or earlier — future dates are not allowed), then tap **Save**.

Tap any manual item later to edit it, record a new dated value, or delete it:

- Totals always use the **most recent date's** value.
- Adding an older date adds history without changing the current value.
- Saving again for the same date updates that date's value.
- Manual assets are counted separately — do not add an asset that is already inside a connected investment account.

## Link a manual debt to a connected account

You can link a manual debt to an existing credit card or loan account so it is not counted twice:

- Choose the account using the mask or ID shown in the picker (account names alone do not match accounts).
- While linked, Plainbook counts the connected account's balance once and keeps your manual value on file.
- If the connected account is later removed, the manual value counts again automatically.
- Only one manual debt can link to each connected account.

## Save a net worth snapshot

Open the info button (**ⓘ**) on **More › Net worth** and tap **Save snapshot** to save a snapshot of today's numbers.

- It records today's connected balances and latest manual values (with their dates and linked account details).
- It does **not** run a bank sync.
- Saved snapshots stay untouched even if you later edit or delete manual items. That includes snapshots from 0.1.2 and earlier that counted a SimpleFIN or file card or loan as money you had.
- The change figure starts at the first snapshot in the period that left out no account counted today. An account you added or removed since then changes it too.
- Snapshots are separate from estimated cash/card history. Plainbook does not save snapshots on a schedule and does not backfill past bank balances.

## API reference (for developers and agents)

These endpoints require a normal app sign-in (session cookie, origin check, and request token):

| Method | Path | What it does |
|---|---|---|
| `POST` | `/api/manual-assets` or `/api/manual-debts` | Create a manual item; returns `id` (`201`) |
| `PUT` | `/api/manual-assets/{id}` or `/api/manual-debts/{id}` | Replace item details and save a dated value (`200`) |
| `DELETE` | `/api/manual-assets/{id}` or `/api/manual-debts/{id}` | Delete the item and its manual history (keeps saved snapshots) |
| `POST` | `/api/valuations/snapshots` | Save a net worth snapshot (`201`) |
| `GET` | `/api/accounts` | Returns totals, `manual_assets`, `manual_debts`, `manual_history`, and `valuation_snapshots` |

**Request body for `POST` and `PUT`:** `name` (1–200 chars), `category` (1–200 chars), `balance_cents` (integer `0` to `10^13`), `balance_as_of` (`YYYY-MM-DD`), and optional nullable `linked_account_id` (debts only). `PUT` requires all fields.

Invalid input returns `400`, missing items return `404`, and linking a second debt to the same account returns `409`. No connected bank account is ever modified.

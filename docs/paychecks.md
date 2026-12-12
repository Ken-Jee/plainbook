# Paychecks

Plainbook plans your money one paycheck at a time.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/hero-dark.png">
  <img alt="Safe to spend on the Home screen, and the bills on this paycheck" src="images/hero-light.png" width="640">
</picture>

## Safe to spend

**Safe to spend = available checking balance − bills due before your next payday.**

Without a checking account, Safe to spend is unavailable. Savings do not count as checking.

A bill due *on* payday belongs to that paycheck, not this one.

## Set up your paycheck

Plainbook scans your past transactions for repeating bills, subscriptions, and pay deposits, combines them with bills you added yourself, and projects upcoming dates. Home, Calendar, and Paychecks always show the same dates and amounts.

By default, your largest regular deposit counts as your paycheck. You can turn on extra paychecks or add one yourself.

- **If your bank labels pay as a transfer:** Home and **Bills › Paychecks** ask **Is this your paycheck?** when Plainbook spots a steady, regular deposit from one payer. Tap **Yes** to count those deposits as pay and income, or **No** so it does not ask again. Transfers between your own accounts, peer-to-peer apps like Zelle, card payments, refunds, and one-off deposits are never suggested.
- **Pick deposits yourself:** if Plainbook does not spot your pay (or you tap **Pick them myself**), check off your pay deposits in **Pick your paychecks**. Plainbook works out the payer, schedule, typical amount, and next payday. If there is no clear rhythm, choose how often you are paid. Tapping **Save** counts every past and future deposit from that payer as pay.
- **Enter by hand:** if needed, tap **Enter it by hand** to type your next payday, take-home pay, and schedule. Home shows **Add your paycheck** until a paycheck is set.
- **Weekends and holidays:** if a twice-a-month or monthly payday lands on a weekend, it shifts to the Friday before. Bank holidays are not adjusted.

## Edit any bill or paycheck

Tap any upcoming amount to change it:

- Change the amount, schedule, date, category, or which paycheck covers it, or skip it.
- Pick **This one** for a single date, or **From now on** for all future dates.
- Every edit supports **Undo** and **Redo**.

## Plan ahead

Open **Bills › Paychecks** to see this paycheck and the upcoming ones. Each paycheck shows **Covered**, **Tight**, or **Short**.

- Drag a bill to another paycheck (or press Space and use the arrow keys).
- Leftover cash carries into the next paycheck by default. You can turn carry-over off in the Paychecks settings button (top right).

## API reference (for developers and agents)

All paycheck screens share one projection:

- `GET /api/planner` — current paycheck, upcoming paychecks, carry-over setting, and `pay_suggestion` (when no paycheck is set).
- `POST /api/series-rules` and `POST /api/series-rules/{id}/undo|redo` — edit or undo amount, date, schedule, paycheck assignment, or skip rules. When rules overlap, the newest wins.
- `GET /api/pay-picks?ids=…&cadence=…` — list recent deposits and preview the detected schedule for selected IDs.
- `POST /api/pay-series` and `PATCH /api/pay-series/{id}` — confirm a suggestion (`match_key`), decline it (`"active": false`), save picked deposits (`match_key`, `picks`, optional `cadence`), or toggle a paycheck series.
- `POST /api/planner/carry` — turn carry-over on or off.

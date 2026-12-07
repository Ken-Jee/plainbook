# Paychecks

Plainbook plans your money one paycheck at a time.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/hero-dark.png">
  <img alt="Safe to spend on the Home screen, and the bills on this paycheck" src="images/hero-light.png" width="640">
</picture>

## Safe to spend

**Safe to spend = what's in checking − the bills due before your next payday.**

A bill due on payday belongs to that paycheck, not this one.

## Where the dates come from

Plainbook looks at your past transactions and finds what repeats: rent, phone, subscriptions and your
pay. It adds the bills you entered yourself, then projects every future bill and paycheck, so the
dashboard, the calendar and the plan always show the same dates and amounts.

Your paycheck is the largest regular deposit. You can also turn on another income, or enter one by
hand. A twice-a-month or monthly payday that lands on a weekend moves to the Friday before. Bank
holidays aren't taken into account.

## Change anything

Tap any amount to change it: the amount, how often it repeats, the day, which paycheck pays it, or
its category. You can also skip one. Choose **This one** to change one date, or **From now on**.
Every change has Undo and Redo.

## The plan

**Bills › Paychecks** shows this paycheck and the next ones. Each is marked **Covered**, **Tight**
or **Short**.

- Drag a bill to another paycheck (or use Space and the arrow keys).
- Whatever one paycheck leaves over carries into the next. You can turn that off.

## For developers

The plan is one projection behind these endpoints: `GET /api/planner`, `POST /api/series-rules`,
`POST /api/series-rules/{id}/undo|redo`, `POST /api/pay-series`, `PATCH /api/pay-series/{id}` and
`POST /api/planner/carry`. When two changes overlap, the newest wins.

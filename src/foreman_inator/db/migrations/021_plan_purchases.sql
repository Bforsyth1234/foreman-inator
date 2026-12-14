-- 021_plan_purchases (#205): one-off money paid for a flat-fee plan on top of its
-- monthly fee, such as a z.ai GLM Coding Plan limit reset (a $9 top-up that lifts the
-- 5-hour / weekly quota early). Recorded by `fman plan-purchase`.
--
--   plan_purchases  one row per purchase.
--     account       the plan account it was paid for (``config.plan_account``: the one
--                   ``plan_quota`` groups models by), so every model on it counts it.
--     usd           what was paid, in USD.
--     purchased_at  when (``--at``, else when it was recorded).
--     note          what it was for (free text; NULL without one).
--
-- Not a ``spend_ledger`` row: a purchase never counts toward ``daily_usd`` /
-- ``monthly_usd`` and never pauses work. It only adds to the plan's cost in the
-- figures that show or amortise that cost, in the month of ``purchased_at``.
CREATE TABLE plan_purchases (
    id           INTEGER PRIMARY KEY,
    account      TEXT NOT NULL,
    usd          REAL NOT NULL CHECK (usd > 0),
    purchased_at TEXT NOT NULL,
    note         TEXT
) STRICT;

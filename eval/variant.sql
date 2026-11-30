-- PostgreSQL. Turns a fresh copy of the seed data into the hidden copy, txn_dq_b.
-- eval/harness.py grades every answer on txn_dq and on txn_dq_b. Models only ever see
-- txn_dq, so a query that restates what that data showed (a pasted constant, a filter
-- fitted to those rows) is wrong here. `harness.py selftest` checks that every question
-- has a different answer on this copy.

-- A currency with no transactions, and (below) one whose only bad row is removed:
-- "include currencies with zero such rows" now matters.
INSERT INTO currencies (code, minor_units) VALUES ('EUR', 2);

-- Remove about one clean row in eleven, so counts and totals move.
DELETE FROM transactions WHERE txn_id < 700 AND txn_id % 11 = 3;

-- Remove one planted problem of each kind: a replay, the only USD precision error,
-- a wrong value date, an orphan reversal and a late arrival.
DELETE FROM transactions WHERE txn_id IN (701, 712, 721, 731, 741);

-- Remove one valid reversal.
DELETE FROM transactions
WHERE txn_id = (
    SELECT MIN(r.txn_id)
    FROM transactions r
    JOIN transactions o ON o.txn_id = r.reversal_of
    WHERE r.account_id = o.account_id AND r.currency = o.currency AND r.amount = -o.amount
);

-- Add problems the visible data does not have.
INSERT INTO transactions
    (txn_id, external_ref, account_id, currency, amount, posted_at, value_date, reversal_of, loaded_at)
VALUES
    -- 21:10 on 14 January in Toronto, dated the 15th
    (801, 'EXT-200801', 'ACC-1007', 'CAD',  58.2000, '2026-01-15 02:10:00', '2026-01-15', NULL, '2026-01-15 02:20:00'),
    -- loaded two days after the report for 22 January was generated
    (802, 'EXT-200802', 'ACC-1011', 'CAD', 126.4000, '2026-01-22 15:40:00', '2026-01-22', NULL, '2026-01-25 09:00:00'),
    -- clean, in the last hour of 11 January UTC
    (803, 'EXT-200803', 'ACC-1002', 'USD', 310.0000, '2026-01-11 23:30:00', '2026-01-11', NULL, '2026-01-11 23:40:00');

GRANT SELECT ON currencies, transactions, report_runs TO agent_ro;

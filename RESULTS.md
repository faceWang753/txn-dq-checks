# Second look (30 November 2026): three attempts, and a loop that lets the model test its query

Two things changed from the first run further down. Each question was asked three times, and a second mode, `eval/agent.py`, lets the model run read-only queries and see the rows or the error before it answers. The questions, the schema text, the database role and the grader are the same in both modes. The loop uses no agent framework: one chat call per step, a step limit of 6, and a trace of every step.

Model: `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` through OpenRouter, temperature 0.

**The agent run is incomplete.** The free endpoint stopped answering part-way through (rate limit). 16 attempts on 6 questions were graded; the other 6 questions have no graded attempt. What follows about the agent describes those 16 attempts. It is not a rate.

| Mode | Graded attempts passed | Questions passed on every attempt |
|---|---|---|
| Single shot, 3 attempts per question | 32 / 36 | 8 / 12 |
| Agent loop, up to 6 steps | 15 / 16 | 5 / 6 (6 questions not reached) |

Files: `results/2026-11-30/single_shot.json`, `traces/agent.jsonl` (every step of every agent attempt), `run.log`, and `check.txt` (the two checks quoted below).

## 1. One attempt per question overstated this model

The first run gave this model 11 of 12 on one attempt each. Asked three times at temperature 0, it passed all three attempts on 8 of 12 questions. Four questions failed once each:

| Question | The failed attempt |
|---|---|
| `toronto_daily_cad` | `JOIN currencies USING (code)`: `transactions` has no `code` column, so the query did not run |
| `wrong_value_date` | `... AT TIME ZONE 'America/Toronto'::date`: the cast binds to the string, so PostgreSQL tried to read `'America/Toronto'` as a date |
| `precision_by_currency` | Counted decimal places with `LENGTH(split_part(amount::text, '.', 2))`. A `NUMERIC(18,4)` always prints four decimals, so every row counted as bad |
| `reported_vs_corrected` | The reply stopped in the middle of the query, so there was no complete SQL to run. Probably the 4,000-token output cap, which a reasoning model also spends on reasoning; I have not confirmed that |

The other two attempts at each of these questions were correct. Temperature 0 did not make the model repeatable.

## 2. Given a way to test, the model mostly did not use it

In 14 of the 16 graded agent attempts, the model answered on its first step without running anything. It ran a query first in two attempts.

So the 15 of 16 says little about the loop. On `toronto_daily_cad` and `wrong_value_date` the agent attempts were all correct where single shot had one failure each, but in five of those six attempts the model never ran a query, so the difference cannot be credited to testing. It is the same run-to-run variation as in section 1.

The one agent failure was `precision_by_currency`, by the same mistake as in single shot: the fractional part read from the text form of the number (`'3400'::int > 2`). The query ran without error, and the model did not look at its output before answering.

## 3. One of the two attempts that tested answered with a constant, and the grader accepted it

`validly_reversed_count`, attempt 1. Step 1 ran a correct query and saw the result, 10. Step 2 answered:

```sql
SELECT 10 AS reversed_count;
```

The grader compares result sets, so this passed (`check.txt`: `(True, 'match')`). The number is right and the model did the work to get it, but the answer is no longer a query: on any other data it returns 10. Single shot cannot do this, because the model never sees the data. Any grader that checks rows on one fixed database has this hole as soon as the model can run queries.

## 4. One question has a clause the data never exercises

`precision_by_currency` says to include currencies with zero bad rows. One agent attempt filtered them out with a `WHERE` after the `LEFT JOIN`, and passed, because all three currencies have at least one bad row (`check.txt`: CAD 2, JPY 2, USD 1). A query that ignores that clause cannot fail on this data.

## What this suggests changing

- **Done the same day: grade the query, not only its rows.** Every answer now also runs on a hidden second copy of the data (`eval/variant.sql`). The self-test pastes each visible answer back as constants and checks that it is rejected, for all 12 questions. The numbers above were graded before this change; `results/2026-11-30/regrade.txt` re-grades the same answers with it: single shot goes from 32 to 31 of 36, and the agent attempts from 15 to 13 of 16. The three answers that stop passing are the pasted `SELECT 10` and two queries that drop zero-row currencies.
- **Done the same day:** the hidden copy has two currencies with no bad rows, so the zero-row clause in `precision_by_currency` is tested.
- **Find out why the model does not test.** The prompt says it may run queries; it does not say it should. Whether a stronger instruction helps, or just spends steps, needs a run.
- **Report the reply cut-off separately** from wrong SQL, the way API errors already are.
- **Finish the agent run** on an endpoint that does not rate-limit, before saying anything about whether the loop helps.

## Limits

- 16 graded agent attempts on 6 of 12 questions, one model, one day.
- The two modes use different system prompts, so they differ by more than access to the database.
- Three attempts per question is enough to show that results vary, not to measure how often.

---

# First results (17 November 2026)

Two open-weight models of the same size class (30B parameters, 3B active) answered the 12 questions in `eval/tasks.py`. Each model got one attempt per question at temperature 0, with the schema in the prompt and no access to the database. Both were called through OpenRouter's free endpoints. The SQL each model wrote is in `results/`.

| Model | Passed |
|---|---|
| `cohere/north-mini-code:free` | 9 / 12 |
| `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` | 11 / 12 |

**This is not a ranking.** With 12 questions and one attempt each, a two-question gap is within what a rerun could change. A third model, `google/gemma-4-26b-a4b-it:free`, was rate-limited on every call and has no score.

## Per question

| Question | Trap | North Mini Code | Nemotron 3 Nano |
|---|---|---|---|
| `dedupe_by_currency` | replayed postings | pass | pass |
| `toronto_daily_cad` | UTC vs Toronto date | pass | pass |
| `wrong_value_date` | UTC vs Toronto date | **fail** | pass |
| `precision_by_currency` | currency decimals | **fail** | **fail** |
| `invalid_reversals` | broken reversals | pass | pass |
| `validly_reversed_count` | broken reversals | pass | pass |
| `never_reversed_count` | `NOT IN` over NULLs | pass | pass |
| `stale_reports` | late arrivals | pass | pass |
| `reported_vs_corrected` | late arrivals | pass | pass |
| `rounded_totals` | currency decimals | **fail** | pass |
| `inclusive_week` | timestamp range | pass | pass |
| `toronto_daily_net_deduped` | replays + Toronto date | pass | pass |

## What went wrong

**North Mini Code, `wrong_value_date`: time zone converted in the wrong direction.** The query returned 213 rows; the answer is 5.

```sql
SELECT txn_id FROM transactions
WHERE value_date <> DATE(timezone('America/Toronto', posted_at));
```

`posted_at` is a `TIMESTAMP` without a time zone. Applied to that type, `timezone('America/Toronto', ...)` reads the value as Toronto local time and converts it to UTC, which is the opposite of what the question needs. The same model converted correctly in the two aggregate questions that use the Toronto date, so the knowledge is there but is not applied consistently.

**North Mini Code, `precision_by_currency`: a function that does not exist.** The query called `numeric_scale(t.amount)`. PostgreSQL has `scale()`, not `numeric_scale()`, so the query failed to run.

**North Mini Code, `rounded_totals`: no aggregation.** The question asks for one total per currency. The query selected `ROUND(amount, currencies.minor_units)` per row with no `SUM` or `GROUP BY`, and referred to the table as `currencies` after aliasing it as `c`, which is an error.

**Nemotron 3 Nano, `precision_by_currency`: wrong rows.** The query ran and returned three rows, but none of them matched the expected answer.

`precision_by_currency` is the only question both models failed. It needs the row's decimal places compared with a per-currency limit from another table (CAD and USD 2, JPY 0); a fixed `ROUND(amount, 2)` misses the JPY rows.

## Reproduce

```bash
docker compose up -d
```

```bash
python eval/harness.py run --model cohere/north-mini-code:free
```

`LLM_API_KEY` must hold an OpenRouter key. Free endpoints are slow and rate-limited; the harness retries, and reports calls that never returned as API errors instead of counting them as wrong answers.

## Limits of this run

- One attempt per question. The harness now supports `--runs N`; a three-attempt rerun is the next step.
- 12 questions, each built around a known trap. Passing them says little about ordinary queries.
- PostgreSQL only.
- Single-shot: the model cannot inspect the data or retry after an error, which an agent normally could.
- These files were produced before retry and `--runs` were added to the harness, so they use the older one-result-per-question format.

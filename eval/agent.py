"""A minimal SQL agent, written without an agent framework, graded by the same grader.

    python eval/agent.py run --model <model-id> --runs 3
    python eval/agent.py report results/agent_<model-id>.json

`harness.py run` gives a model one attempt per question and no access to the database.
Here the model works in steps: it can run read-only queries, see the first rows or the
error, and decide when to answer. Everything else is held equal: the same questions, the
same schema text, the same database role and the same grader. Every step is written to a
trace file, so a failure can be read instead of guessed at.

The loop is deliberately small: one chat-completion call per step, a two-word text
protocol instead of a tool-calling API (so any chat model can be tested), and a fixed
step limit as the only stopping rule besides the model's own answer.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from harness import (DSN, MAX_ROWS, MAX_TOKENS, MAX_TRIES, RETRY_STATUS, TIMEOUT_MS,
                     ModelError, extract_sql, grade)
from tasks import SCHEMA_DOC, TASKS

SHOW_ROWS = 20       # rows of a result the model gets to see
OBS_CHARS = 2500     # hard cap on one observation, so a wide result cannot flood the context

SYSTEM_PROMPT = """\
You answer questions about a PostgreSQL 16 database by writing SQL. You work in steps.

In each reply, write one line that is either `ACTION: run` or `ACTION: answer`, followed by \
exactly one SQL query in a ```sql fenced block.

- run: the query is executed read-only and you are shown its first rows, or its error. Use \
it to look at the data or to test a draft.
- answer: the query is your final answer. It is run on this database and on a second copy \
with different rows, and must be right on both, so it has to compute the answer rather than \
state it. You get no feedback. It must be a single read-only SELECT that returns exactly the requested columns \
in the requested order.

You have at most {max_steps} steps in total, and the last one must be an answer."""

NOT_UNDERSTOOD = ("Your reply was not understood. Write one line `ACTION: run` or "
                  "`ACTION: answer`, then exactly one SQL query in a ```sql fenced block.")

ACTION_RE = re.compile(r"ACTION:\W*(run|answer)", re.IGNORECASE)


def run_visible(sql):
    """Run a query the way harness.run_sql does, but also return the column names.

    The guards are the same on purpose: role agent_ro, read-only transaction, statement
    timeout, one statement only, always rolled back. Returns (columns, rows, error).
    """
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        return None, None, "empty query"
    try:
        with psycopg.connect(DSN) as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(f"SET LOCAL statement_timeout = {TIMEOUT_MS}")
                    cur.execute(sql, prepare=True)
                    if cur.description is None:
                        return None, None, "statement returned no result set"
                    columns = [col.name for col in cur.description]
                    rows = cur.fetchmany(MAX_ROWS + 1)
                    if len(rows) > MAX_ROWS:
                        return None, None, f"more than {MAX_ROWS} rows"
                    return columns, rows, None
            finally:
                conn.rollback()
    except psycopg.Error as exc:
        return None, None, str(exc).strip().splitlines()[0]


def observe(sql):
    """Return (text shown to the model, whether the query failed)."""
    columns, rows, err = run_visible(sql)
    if err:
        return f"ERROR: {err}", True
    head = f"{len(rows)} row(s)" + (f", first {SHOW_ROWS} shown" if len(rows) > SHOW_ROWS else "")
    lines = [" | ".join(columns)]
    lines += [" | ".join("NULL" if v is None else str(v) for v in row) for row in rows[:SHOW_ROWS]]
    return (head + "\n" + "\n".join(lines))[:OBS_CHARS], False


def chat(base_url, api_key, model, messages, temperature):
    """One chat-completion call with retries. Returns (text, usage)."""
    body = {"model": model, "temperature": temperature, "max_tokens": MAX_TOKENS, "messages": messages}
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    delay = 5
    for attempt in range(MAX_TRIES):
        last_try = attempt == MAX_TRIES - 1
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.load(resp)
            return data["choices"][0]["message"].get("content") or "", data.get("usage") or {}
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_STATUS or last_try:
                raise ModelError(f"HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError) as exc:
            if last_try:
                raise ModelError(f"{type(exc).__name__}: {exc}") from exc
        time.sleep(delay)
        delay = min(delay * 2, 60)


def squash(sql):
    return " ".join(sql.split()).rstrip(";").strip().lower()


def solve(task, args, api_key, trace, run_no):
    """Run the loop for one question. Returns (final_sql, outcome, facts)."""
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(max_steps=args.max_steps)},
        {"role": "user", "content": f"{SCHEMA_DOC}\nQuestion: {task['question']}"},
    ]
    facts = {"steps": 0, "queries_run": 0, "query_errors": 0, "replies_not_understood": 0,
             "prompt_tokens": 0, "completion_tokens": 0}
    ran = []

    def log(step, action, sql, shown, reply, started):
        trace.write(json.dumps({
            "task": task["id"], "run": run_no, "step": step, "action": action, "sql": sql,
            "observation": shown, "reply": reply, "seconds": round(time.time() - started, 1),
        }) + "\n")
        trace.flush()

    for step in range(1, args.max_steps + 1):
        started = time.time()
        reply, usage = chat(args.base_url, api_key, args.model, messages, args.temperature)
        facts["steps"] = step
        facts["prompt_tokens"] += usage.get("prompt_tokens") or 0
        facts["completion_tokens"] += usage.get("completion_tokens") or 0
        match = ACTION_RE.search(reply)
        sql = extract_sql(reply) if "```" in reply else ""

        if match and sql and match.group(1).lower() == "answer":
            log(step, "answer", sql, "", reply, started)
            facts["answer_was_test_run"] = squash(sql) in ran
            return sql, "answered", facts

        if match and sql:
            shown, failed = observe(sql)
            action = "run"
            ran.append(squash(sql))
            facts["queries_run"] += 1
            facts["query_errors"] += failed
        else:
            shown, action = NOT_UNDERSTOOD, "not_understood"
            facts["replies_not_understood"] += 1

        left = args.max_steps - step
        shown += f"\nSteps left: {left}." + (" Your next reply must be ACTION: answer." if left == 1 else "")
        log(step, action, sql, shown, reply, started)
        messages += [{"role": "assistant", "content": reply}, {"role": "user", "content": shown}]

    return "", "no_answer", facts


def cmd_run(args):
    api_key = os.environ.get("LLM_API_KEY")
    if not api_key:
        print("Set LLM_API_KEY in the environment.", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    (out_dir / "traces").mkdir(parents=True, exist_ok=True)
    stem = "agent_" + re.sub(r"[^A-Za-z0-9._-]+", "_", args.model)
    trace_file = out_dir / "traces" / (stem + ".jsonl")
    tasks = [t for t in TASKS if not args.only or t["id"] in args.only]
    results = []
    with trace_file.open("w") as trace:
        for task in tasks:
            attempts = []
            for run_no in range(1, args.runs + 1):
                try:
                    sql, outcome, facts = solve(task, args, api_key, trace, run_no)
                except ModelError as exc:
                    attempts.append({"run": run_no, "status": "api_error", "reason": str(exc), "sql": ""})
                    continue
                if outcome == "answered":
                    passed, reason = grade(task, sql)
                else:
                    passed, reason = False, f"no answer within {args.max_steps} steps"
                attempts.append({"run": run_no, "status": "pass" if passed else "fail", "reason": reason,
                                 "sql": sql, "outcome": outcome, **facts})
            n_pass = sum(a["status"] == "pass" for a in attempts)
            n_err = sum(a["status"] == "api_error" for a in attempts)
            fails = [a["reason"] for a in attempts if a["status"] == "fail"]
            print(f"{n_pass}/{len(attempts) - n_err} {task['id']}"
                  f"{f'  ({n_err} API errors)' if n_err else ''}{'  ' + fails[0] if fails else ''}", flush=True)
            results.append({"id": task["id"], "traps": task["traps"], "attempts": attempts})

    every = [a for r in results for a in r["attempts"]]
    graded = [a for a in every if a["status"] != "api_error"]
    n_pass = sum(a["status"] == "pass" for a in graded)
    n_solid = sum(
        1 for r in results
        if any(a["status"] != "api_error" for a in r["attempts"])
        and all(a["status"] != "fail" for a in r["attempts"])
    )
    print(f"\n{args.model} (agent, up to {args.max_steps} steps): {n_pass}/{len(graded)} graded attempts "
          f"passed, {len(every) - len(graded)} API errors, {n_solid}/{len(results)} tasks passed on every "
          f"graded attempt")
    out_file = out_dir / (stem + ".json")
    out_file.write_text(json.dumps({
        "mode": "agent",
        "model": args.model,
        "base_url": args.base_url,
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "runs_per_task": args.runs,
        "max_steps": args.max_steps,
        "temperature": args.temperature,
        "attempts_passed": n_pass,
        "attempts_graded": len(graded),
        "api_errors": len(every) - len(graded),
        "tasks_always_passed": n_solid,
        "tasks": len(results),
        "prompt_tokens": sum(a.get("prompt_tokens", 0) for a in graded),
        "completion_tokens": sum(a.get("completion_tokens", 0) for a in graded),
        "trace_file": str(trace_file),
        "results": results,
    }, indent=2) + "\n")
    print(f"wrote {out_file} and {trace_file}")
    return 0


def cmd_report(args):
    """Print a Markdown report: a per-task table, then every failed attempt step by step.

    It states only what can be read off the run (which query failed, how many steps, whether
    the answer had been test-run). Why the model went wrong is left blank for a person.
    """
    data = json.loads(Path(args.result).read_text())
    steps = {}
    trace_file = Path(data.get("trace_file", ""))
    if trace_file.is_file():
        for line in trace_file.read_text().splitlines():
            rec = json.loads(line)
            steps.setdefault((rec["task"], rec["run"]), []).append(rec)
    questions = {t["id"]: t["question"] for t in TASKS}

    print(f"# Agent run: `{data['model']}`\n")
    print(f"Run at {data['run_at']}, {data['runs_per_task']} attempt(s) per question, up to "
          f"{data['max_steps']} steps each, temperature {data['temperature']}.\n")
    print(f"- {data['attempts_passed']} of {data['attempts_graded']} graded attempts passed")
    print(f"- {data['tasks_always_passed']} of {data['tasks']} questions passed on every graded attempt")
    print(f"- {data['api_errors']} attempts lost to API errors (not graded)")
    print(f"- {data['prompt_tokens']:,} prompt tokens, {data['completion_tokens']:,} completion tokens\n")

    print("| Question | Passed | Mean steps | Attempts that hit a query error | Answers never test-run |")
    print("|---|---|---|---|---|")
    for r in data["results"]:
        graded = [a for a in r["attempts"] if a["status"] != "api_error"]
        if not graded:
            print(f"| `{r['id']}` | no graded attempt | | | |")
            continue
        answered = [a for a in graded if a.get("outcome") == "answered"]
        print(f"| `{r['id']}` | {sum(a['status'] == 'pass' for a in graded)}/{len(graded)} "
              f"| {sum(a['steps'] for a in graded) / len(graded):.1f} "
              f"| {sum(a['query_errors'] > 0 for a in graded)} "
              f"| {sum(not a.get('answer_was_test_run') for a in answered)} |")

    print("\n## Failed attempts\n")
    n_failed = 0
    for r in data["results"]:
        for a in r["attempts"]:
            if a["status"] != "fail":
                continue
            n_failed += 1
            print(f"### `{r['id']}`, attempt {a['run']}: {a['reason']}\n")
            print(f"Question: {questions.get(r['id'], '')}\n")
            for rec in steps.get((r["id"], a["run"]), []):
                shown = (rec["observation"].splitlines() or [""])[0]
                print(f"{rec['step']}. **{rec['action']}**" + (f": {shown}" if rec["action"] != "answer" else ""))
                if rec["sql"]:
                    print("\n   ```sql\n   " + "\n   ".join(rec["sql"].strip().splitlines()) + "\n   ```")
            print("\nCause (to be labelled by a person): \n")
    if not n_failed:
        print("None.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="let a model work on every question in steps, and grade its answer")
    run.add_argument("--model", required=True, help="model id as the API expects it")
    run.add_argument("--base-url", default=os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
                     help="any OpenAI-compatible chat completions endpoint")
    run.add_argument("--runs", type=int, default=1, help="attempts per question")
    run.add_argument("--max-steps", type=int, default=6, help="step limit per attempt, the answer included")
    run.add_argument("--temperature", type=float, default=0.0)
    run.add_argument("--only", nargs="*", help="task ids to run (default: all)")
    run.add_argument("--out", default="results", help="directory for the result and trace files")
    report = sub.add_parser("report", help="print a Markdown report of a run, with every failure step by step")
    report.add_argument("result", help="a results/agent_*.json file")
    args = parser.parse_args()
    return {"run": cmd_run, "report": cmd_report}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())

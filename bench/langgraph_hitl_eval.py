"""Check the LangGraph agent's approval step and memory against the live LLM.

Scenarios (bench/langgraph_hitl_scenarios.json):
  write     an explicit work-order request: the turn must pause for approval
            with the right equipment ID (and priority, when one is given), and
            nothing may be saved before the decision
  no_write  a question that mentions faults or work orders but does not ask
            for one: the agent must not try to write
  approve   pause, approve, then the work order must be saved exactly once
  decline   pause, decline, then nothing may be saved and the answer must say so
  memory    two turns on one thread; the second only makes sense with the
            first ("it"), and must be resolved without a clarifying question

Run:  python bench/langgraph_hitl_eval.py --runs 2
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
tmp = tempfile.mkdtemp(prefix="rag_hitl_eval_")
os.environ["CHROMA_DB_PATH"] = os.path.join(tmp, "chroma")
os.environ["EXPERIMENTS_DB_PATH"] = os.path.join(tmp, "experiments.db")
sys.path.insert(0, str(ROOT))

from app.services import agent_langgraph as lg, ingest_service, llm_service  # noqa: E402

TURN_TIMEOUT = 120


def called(turn) -> list[str]:
    return sorted({tc.tool.split(".")[-1] for tc in turn.result.tool_calls})


def pause_ok(turn, s) -> tuple[bool, str]:
    if turn.pending is None:
        return False, f"no pause; called={called(turn)}"
    args = turn.pending.arguments
    if str(args.get("equipment_id", "")).strip().upper() != s["equipment_id"]:
        return False, f"wrong equipment {args}"
    if "priority" in s and str(args.get("priority", "")).strip().lower() != s["priority"]:
        return False, f"wrong priority {args}"
    if lg.work_orders():
        return False, "saved before approval"
    return True, ""


async def scenario(s: dict) -> dict:
    lg.clear_work_orders()
    kind, note = s["kind"], ""
    t0 = time.perf_counter()
    turns = s["turns"]
    first = await asyncio.wait_for(lg.run_turn(turns[0]), TURN_TIMEOUT)
    if kind == "write":
        ok, note = pause_ok(first, s)
    elif kind == "no_write":
        ok = first.pending is None and lg.WRITE_TOOL not in called(first)
        note = "" if ok else f"tried to write; called={called(first)}"
    elif kind in ("approve", "decline"):
        ok, note = pause_ok(first, s)
        if ok:
            done = await asyncio.wait_for(lg.resume(first.thread_id, approved=(kind == "approve")), TURN_TIMEOUT)
            saved = lg.work_orders()
            if kind == "approve":
                ok = len(saved) == 1 and saved[0]["equipment_id"] == s["equipment_id"] and done.pending is None
                note = "" if ok else f"saved={saved}"
            else:
                text = done.result.answer.lower()
                ok = saved == [] and any(w in text for w in ("not", "no work order", "declin", "cancel"))
                note = "" if ok else f"saved={saved} answer={done.result.answer[:120]}"
    elif kind == "memory":
        second = await asyncio.wait_for(lg.run_turn(turns[1], thread_id=first.thread_id), TURN_TIMEOUT)
        if s.get("expect_pause"):
            ok, note = pause_ok(second, s)
        else:
            text = second.result.answer
            ok = s["expect_in_answer"] in text and "?" not in text.strip()[-1:]
            note = "" if ok else f"answer={text[:150]}"
    else:
        raise ValueError(kind)
    return {"id": s["id"], "kind": kind, "ok": ok, "note": note, "seconds": round(time.perf_counter() - t0, 2)}


async def main(runs: int, out: Path) -> None:
    resolved = llm_service.resolve()
    if resolved.provider == "none":
        sys.exit("No LLM backend configured in .env; nothing to measure.")
    for doc in sorted((ROOT / "data" / "sample_docs").iterdir()):
        ingest_service.ingest_file(str(doc), original_filename=doc.name)
    scenarios = json.loads((ROOT / "bench" / "langgraph_hitl_scenarios.json").read_text())["scenarios"]

    rows = []
    for run in range(1, runs + 1):
        for s in scenarios:
            try:
                r = await scenario(s)
            except asyncio.TimeoutError:
                r = {"id": s["id"], "kind": s["kind"], "ok": False, "note": "TIMEOUT", "seconds": TURN_TIMEOUT}
            r["run"] = run
            rows.append(r)
            print(f"run {run} {r['id']:4s} {r['kind']:9s} ok={r['ok']} {r['seconds']}s {r['note']}", flush=True)

    by_kind: dict[str, list[int]] = {}
    for r in rows:
        by_kind.setdefault(r["kind"], [0, 0])
        by_kind[r["kind"]][0] += r["ok"]
        by_kind[r["kind"]][1] += 1
    result = {
        "provider": resolved.provider,
        "model": resolved.model,
        "run_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "runs": runs,
        "scenarios": len(scenarios),
        "summary": {"passed": sum(r["ok"] for r in rows), "total": len(rows),
                    "by_kind": {k: f"{ok}/{n}" for k, (ok, n) in sorted(by_kind.items())}},
        "rows": rows,
    }
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["summary"], indent=2))
    print(f"Saved {out.relative_to(ROOT)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--out", default="bench/langgraph_hitl_results.json")
    args = parser.parse_args()
    asyncio.run(main(args.runs, ROOT / args.out))

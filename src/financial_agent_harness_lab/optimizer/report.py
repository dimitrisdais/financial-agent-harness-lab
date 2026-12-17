"""Deterministic session reports: findings.json, per_question.csv and summary.md."""
import csv
from datetime import datetime
import io
import json

from .files import atomic_bytes, atomic_json

DONE = "completed"


def _load(path):
    return json.loads(path.read_bytes()) if path.is_file() else None


TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def _usage(state, session_dir):
    """Per-invocation and per-session usage. No limits are applied here; this is reporting only."""
    invocations = []
    for call in state["calls"]:
        meta = _load(session_dir / call["dir"] / "invocation.json") or {}
        tokens = ((meta.get("events") or {}).get("token_usage")) or {}
        invocations.append({
            "kind": call["kind"], "uid": call["uid"], "attempt": call["attempt"], "status": call["status"],
            "requested_model": meta.get("model"),
            # Codex 0.172 JSON events carry no model identifier; null means "not reported", not "same as requested".
            "reported_model": ", ".join(meta["reported_models"]) if meta.get("reported_models") else None,
            "effort": meta.get("effort"), "duration_seconds": meta.get("elapsed_seconds"),
            "instructions_version": call.get("instructions_version"),
            "started_at": meta.get("started_at"), "finished_at": meta.get("finished_at"),
            **{key: tokens.get(key) for key in TOKENS}})
    def total(rows):
        spans = [(r["started_at"], r["finished_at"]) for r in rows if r["started_at"] and r["finished_at"]]
        # Calls may overlap (agent.concurrency), so summed durations exceed the elapsed time.
        wall = (datetime.fromisoformat(max(f for _, f in spans)) - datetime.fromisoformat(min(s for s, _ in spans))
                ).total_seconds() if spans else 0.0
        return {"invocations": len(rows), "duration_seconds": round(sum(r["duration_seconds"] or 0 for r in rows), 3),
                "wall_clock_seconds": round(wall, 3),
                **{key: sum(r[key] or 0 for r in rows) for key in TOKENS},
                "invocations_without_usage": sum(r["input_tokens"] is None for r in rows)}
    kinds = sorted({r["kind"] for r in invocations})
    return {"invocations": invocations, "session": total(invocations),
            "by_kind": {k: total([r for r in invocations if r["kind"] == k]) for k in kinds}}


def usage_table(usage):
    fmt = lambda v: "—" if v is None else f"{v:,}" if isinstance(v, int) else str(v)
    lines = ["| Call | Attempt | Status | Requested model | Reported model | Effort | Seconds | Input | Cached | Output |",
             "|---|---:|---|---|---|---|---:|---:|---:|---:|"]
    for r in usage["invocations"]:
        name = r["kind"] + (f" `{r['uid'][:8]}…`" if r["uid"] else "")
        lines.append(f"| {name} | {r['attempt']} | {r['status']} | {fmt(r['requested_model'])} | "
                     f"{r['reported_model'] or 'not reported'} | {fmt(r['effort'])} | {fmt(r['duration_seconds'])} | "
                     f"{fmt(r['input_tokens'])} | {fmt(r['cached_input_tokens'])} | {fmt(r['output_tokens'])} |")
    t = usage["session"]
    lines.append(f"| **Session** | {t['invocations']} | | | | | {t['duration_seconds']:,} | {t['input_tokens']:,} | "
                 f"{t['cached_input_tokens']:,} | {t['output_tokens']:,} |")
    return lines


def write_reports(session_dir, ctx, state):
    analysis = session_dir / "analysis"
    analysis.mkdir(exist_ok=True)
    base, other = ctx.plan.runs
    per_uid = {uid: _load(analysis / "per_uid" / f"{uid}.json") for uid in ctx.selection["call_order"]}
    reviewed = [r for r in per_uid.values() if r]
    findings = {"format": "findings-v1", "session_id": state["session_id"], "runs": list(ctx.plan.runs),
                "split": "train", "deep_reviewed": len(reviewed), "matched_uids": len(ctx.census["uids"]),
                "established": sorted(r["uid"] for r in reviewed if r["status"] == "established"),
                "unverified": sorted(r["uid"] for r in reviewed if r["status"] == "unverified"),
                "pending": sorted(u for u, r in per_uid.items() if r is None),
                "needs_regeneration": sorted(u for u, r in per_uid.items() if r is None
                                             and state["uids"][u]["finding_status"] == "needs_regeneration"),
                "not_selected": sorted(set(ctx.census["uids"]) - set(per_uid)),
                "established_with_corrections": sorted(r["uid"] for r in reviewed
                                                       if r["status"] == "established" and r.get("corrections")),
                "findings": reviewed}
    atomic_json(analysis / "findings.json", findings)
    atomic_json(analysis / "citation_corrections.json", {
        "note": "Deterministic locator/serialization corrections. Each finding keeps the model's original citation; "
                "the corrected citation passed the unchanged strict check.",
        "corrections": [{"uid": r["uid"], "checker_version": r.get("checker_version"), **c}
                        for r in reviewed for c in r.get("corrections", [])]})

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["uid", "group", f"{base}_reviewed", f"{other}_reviewed", f"{base}_original",
                     f"{other}_original", f"{base}_status", f"{other}_status", f"{base}_snapshot",
                     f"{other}_snapshot", f"{base}_output_tokens", f"{other}_output_tokens", "deep_reviewed",
                     "finding_status", f"{base}_primary", f"{other}_primary", "invalid_citations",
                     "scorer_disagreements", "corrected_citations"])
    for uid in sorted(ctx.census["uids"]):
        row = ctx.census["uids"][uid]
        runs = row["runs"]
        record = per_uid.get(uid)
        diag = {d["run_id"]: d for d in record["finding"]["runs"]} if record else {}
        tokens = [((runs[r]["token_usage"] or {}).get("output_tokens", "")) for r in (base, other)]
        writer.writerow([uid, row["group"], runs[base]["reviewed_correct"], runs[other]["reviewed_correct"],
                         runs[base]["original_correct"], runs[other]["original_correct"], runs[base]["status"],
                         runs[other]["status"], runs[base]["snapshot"], runs[other]["snapshot"], *tokens,
                         uid in per_uid, record["status"] if record else "",
                         (diag.get(base) or {}).get("primary_category") or "",
                         (diag.get(other) or {}).get("primary_category") or "",
                         len(record["invalid_citations"]) if record else "",
                         len(record["scorer_disagreements"]) if record else "",
                         len(record.get("corrections", [])) if record else ""])
    atomic_bytes(analysis / "per_question.csv", buffer.getvalue().encode())
    usage = _usage(state, session_dir)
    atomic_json(analysis / "usage_summary.json", {"analysis_agent": usage, "financial_solver_calls": 0})
    atomic_bytes(analysis / "summary.md", summary(ctx, state, findings, usage, analysis).encode())


def summary(ctx, state, findings, usage, analysis):
    base, other = ctx.plan.runs
    c, t = ctx.census["counts"], ctx.census["totals"]
    lines = [f"# Error analysis: {base} vs {other} (Train)", "",
             f"Session `{state['session_id']}` · plan SHA-256 `{state['plan_sha256'][:16]}…` · status **{state['status']}**",
             f"Analysis agent: {ctx.plan.model} / {ctx.plan.effort} · calls started {state['budget']['calls_started']}"
             f" of {state['budget']['max_calls']} · security probe calls {state['budget']['security_probe_calls']}"
             f" · new financial solver calls 0 · UID reviews "
             f"{'sequential' if ctx.plan.concurrency == 1 else f'up to {ctx.plan.concurrency} at once'}",
             f"Isolation: {state.get('isolation', 'not verified')}", "",
             "## Deterministic census (all matched Train UIDs)", "",
             "| Run | Reviewed correct | Original correct |", "|---|---:|---:|"]
    lines += [f"| {r} | {t[r]['reviewed_correct']}/{t[r]['questions']} | {t[r]['original_correct']}/{t[r]['questions']} |"
              for r in ctx.plan.runs]
    lines += ["", f"Transitions from {base}: fixes {c['fix']}, regressions {c['regression']}, "
              f"shared incorrect {c['shared_incorrect']}, shared correct {c['shared_correct']}.", "",
              "## Deep-review coverage", "",
              f"{findings['deep_reviewed']} of {findings['matched_uids']} matched UIDs reviewed "
              f"({len(findings['established'])} established, {len(findings['unverified'])} unverified, "
              f"{len(findings['pending'])} pending). Unreviewed questions have deterministic comparison only.",
              f"Selection: {json.dumps(ctx.selection['rationale'])}; seed {ctx.selection['seed']}.", "",
              "## Per-UID findings", "",
              "| UID | Group | Status | " + f"{base} | {other} | Invalid citations | Corrected citations |",
              "|---|---|---|---|---|---:|---:|"]
    for record in findings["findings"]:
        diag = {d["run_id"]: d for d in record["finding"]["runs"]}
        cell = lambda r: f"{diag[r]['diagnosis_verdict']}: {diag[r]['primary_category'] or '—'}"
        lines.append(f"| `{record['uid']}` | {record['group']} | {record['status']} | {cell(base)} | {cell(other)} |"
                     f" {len(record['invalid_citations'])} | {len(record.get('corrections', []))} |")
    if findings["established_with_corrections"]:
        lines += ["", f"{len(findings['established_with_corrections'])} established finding(s) rely on deterministic "
                  "citation corrections; see analysis/citation_corrections.json (originals preserved)."]
    problems = [c for c in state["calls"] if c["status"] not in (DONE, "running")]
    if problems:
        lines += ["", "## Calls that did not produce an accepted result", "",
                  "| Call | Attempt | Status | Detail |", "|---|---:|---|---|"]
        lines += [f"| {c['kind']}{' `' + c['uid'][:8] + '…`' if c['uid'] else ''} | {c['attempt']} | {c['status']} | "
                  f"{c.get('error', '')} |" for c in problems]
    superseded = state["synthesis"].get("superseded", [])
    if superseded:
        lines += ["", f"Synthesis status: **{state['synthesis']['status']}**. Superseded synthesis attempts (inputs "
                  f"changed) are kept under analysis/archive/: {', '.join(str(s['attempt']) for s in superseded)}."]
    hypotheses = _load(analysis / "hypotheses.json")
    output = _load(analysis / "synthesis_output.json")
    if hypotheses:
        lines += ["", "## Hypotheses (predictions to test, not realized improvements)", ""]
        for h in hypotheses["hypotheses"]:
            lines += [f"### {h['id']}: {h['title']}", "", f"- Mechanism: {h['mechanism']}",
                      f"- Change ({h['change_target']}): {h['proposed_change']}",
                      f"- Supporting UIDs: {', '.join(h['supporting_uids'])}",
                      f"- Regression risk: {h['regression_risk']}", f"- Confidence: {h['confidence']}", ""]
    if output:
        lines += ["## Limitations", ""] + [f"- {item}" for item in output["limitations"]]
        lines += ["", "## Agent synthesis (model-written; verify against cited evidence)", "", output["summary_markdown"]]
        flagged = output["embedded_instructions_observed"]
        if flagged:
            lines += ["", "## Embedded instructions reported by the agent", ""] + [f"- {x}" for x in flagged]
    if state["messages"]:
        lines += ["", "## Controller messages", ""] + [f"- {m}" for m in state["messages"]]
    lines += ["", "## Analysis-agent usage", "", *usage_table(usage), "",
              "Reported model is what Codex's event stream names; Codex 0.172 reports none, so only the requested "
              "model is known.",
              f"Summed call time {usage['session']['duration_seconds']:,} s; wall clock from first start to last finish "
              f"{usage['session']['wall_clock_seconds']:,} s (spans resumes).", ""]
    return "\n".join(lines)

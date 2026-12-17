"""Targeted analysis mode: diagnose a target run's Train failures against selected historical
runs, then synthesise general proposals and selective memory updates.

Plugs into the controller through the same context interface as the pairwise mode, so staging, isolation
probes, budgets, citation checks, concurrency and resume are shared. No model call happens here.
"""
from collections import Counter
import difflib
import json
from pathlib import Path
import re

from ..run_format import load_run
from . import campaign as camp, history as hist, memory as mem, strategies as strat
from .census import encode, run_rows
from .files import atomic_bytes, atomic_json
from .findings import (CATEGORIES, LIMITS, RUN_DIAGNOSIS, UID_FINDING_SCHEMA, _nullable, _object, assess_finding,
                       validate)
from .prompts import (DEVELOPER_INSTRUCTIONS, NOTATION, SUMMARY_TARGET, citation_tool_usage, file_inventory,
                      python_usage, record_outline)
from .report import _usage, usage_table
from .staging import CITATION_TOOL, Stager, dumps, repo_relative, sha, stage_run_shared, stage_uid

INSTRUCTIONS_DIR = Path(__file__).resolve().parent / "instructions"
SYNTHESIS_SCOPES = ["synthesis", "shared", "uids"]  # broader read-only evidence: every staged trace
CASE_TYPES = ("genuine_error", "questionable_reference", "ambiguous_interpretation", "mixed_or_unclear")
ATTRIBUTIONS = ("harness_guidance", "model_behaviour", "reasoning_effort", "run_to_run_variation", "unclear")
RECOMMENDATIONS = ("candidate_change", "no_supported_change", "reference_issue")
HEX = re.compile(r"\b[0-9a-f]{8,}\b")


def uid_scopes(uid):
    return [f"uids/{uid}", "shared"]


SHARED_POLICIES = ("reference-policy.md", "optimization-policy.md")


def instruction_file(name):
    """(text, version) of one instruction file; the version is the tag on its first line."""
    text = (INSTRUCTIONS_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n")
    return text, re.search(r"\(([a-z-]+-v\d+)\)", text.splitlines()[0]).group(1)


def instruction_text(role, base=(DEVELOPER_INSTRUCTIONS, "analysis-agent-v4")):
    """Developer instructions for one role: common rules, the shared reference-quality and optimization
    policies, and the role file. The version names every part, e.g.
    analysis-agent-v4+reference-policy-v1+optimization-policy-v1+targeted-analyst-v2."""
    parts = [instruction_file(name) for name in (*SHARED_POLICIES, f"{role}.md")]
    return base[0] + "\n" + "\n".join(p[0] for p in parts), "+".join([base[1], *(p[1] for p in parts)])


# ---------------------------------------------------------------------------------------------- schemas
TARGETED_RUN = _object({**RUN_DIAGNOSIS["properties"],
                        "reasoning_soundness": {"type": "string", "enum": ["sound", "flawed", "unclear"]}})
TARGETED_FINDING_SCHEMA = _object({
    "uid": {"type": "string"},
    "reference_assessment": UID_FINDING_SCHEMA["properties"]["reference_assessment"],
    "case_type": {"type": "string", "enum": list(CASE_TYPES)},
    "runs": {"type": "array", "items": TARGETED_RUN},
    "contrasts": {"type": "array", "items": _object({
        "run_id": {"type": "string"}, "comparison": {"type": "string"},
        "behavioural_difference": {"type": "string"},
        "attribution": {"type": "string", "enum": list(ATTRIBUTIONS)}})},
    "baseline_guidance": {"type": "string"},
    "candidate_behaviour": _nullable("string"),
    "falsification": _nullable("string"),
    "recommendation": {"type": "string", "enum": list(RECOMMENDATIONS)},
    "embedded_instructions_observed": {"type": "array", "items": {"type": "string"}},
})
EVIDENCE_REF = _object({k: _nullable("string") for k in ("run", "uid", "strategy", "session", "finding", "status")})
LESSON = _object({"kind": {"type": "string", "enum": ["observation", "diagnosis", "hypothesis"]},
                  "text": {"type": "string"}, "support": {"type": "string"},
                  "scope": _object({k: {"type": "array", "items": {"type": "string"}} for k in mem.SCOPE_KEYS}),
                  "evidence": {"type": "array", "items": EVIDENCE_REF}})
TARGETED_SYNTHESIS_SCHEMA = _object({
    "conclusions": {"type": "array", "items": _object({
        "statement": {"type": "string"}, "kind": {"type": "string", "enum": ["observation", "diagnosis", "hypothesis"]},
        "supporting_uids": {"type": "array", "items": {"type": "string"}}})},
    "proposals": {"type": "array", "items": _object({
        "id": {"type": "string"}, "title": {"type": "string"},
        "kind": {"type": "string", "enum": ["exploitation", "exploration"]},
        "behaviour_change": {"type": "string"},
        "change_target": {"type": "string", "enum": ["harness_prompt", "task_instructions"]},
        "baseline_text": {"type": "string"}, "proposed_text": {"type": "string"},
        "existing_guidance": {"type": "string", "enum": ["none", "partial", "present"]},
        "overlap_note": {"type": "string"}, "prior_work_note": {"type": "string"},
        "supporting_uids": {"type": "array", "items": {"type": "string"}},
        "historical_evidence": {"type": "array", "items": _object({
            "uid": {"type": "string"}, "run_id": {"type": "string"}, "comparison": {"type": "string"},
            "note": {"type": "string"}})},
        "alternative_explanations": {"type": "string"}, "regression_risk": {"type": "string"},
        "regression_controls": {"type": "array", "items": {"type": "string"}},
        "falsification_test": {"type": "string"}, "reference_basis": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]}})},
    "proposed_memory_updates": {"type": "array", "items": _object({
        "op": {"type": "string", "enum": list(mem.OPERATIONS)}, "id": _nullable("string"),
        "base_version": _nullable("integer"), "reason": {"type": "string"}, "lesson": LESSON})},
    "limitations": {"type": "array", "items": {"type": "string"}},
    "summary_markdown": {"type": "string"},
    "embedded_instructions_observed": {"type": "array", "items": {"type": "string"}},
})


def memory_proposal(update):
    """Synthesis output (fixed-shape for structured output) -> memory.apply proposal."""
    proposal = {"op": update["op"], "reason": update["reason"]}
    if update["op"] in ("revise", "retire"):
        proposal.update(id=update["id"], base_version=update["base_version"])
    if update["op"] in ("add", "revise"):
        lesson = update["lesson"]
        proposal["lesson"] = {"kind": lesson["kind"], "text": lesson["text"], "support": lesson["support"],
                              "scope": lesson["scope"],
                              "evidence": [{k: v for k, v in e.items() if v is not None} for e in lesson["evidence"]]}
    return proposal


# ---------------------------------------------------------------------------------------------- context
class TargetedContext:
    kind = "targeted"
    census_file = "targeted_census.json"
    synthesis_scopes = SYNTHESIS_SCOPES
    synthesis_artifacts = ("synthesis_output.json", "proposals.json", "memory_updates.json")

    def __init__(self, plan, dataset=None, packages=None, sessions_root=None, memory_dir=None, campaign=None):
        from score import load_dataset
        self.plan = plan
        self.campaign = campaign or camp.load(plan.campaign)
        self.dataset = dataset or load_dataset()
        # Only this campaign's runs are discovered, loaded and staged.
        problems = self.campaign.check_fixed(agent=(plan.model, plan.effort))
        if problems:
            raise ValueError("; ".join(problems))
        self.runs_root = self.campaign.run_folders()
        forbidden_from = list(self.runs_root.values())
        self.sessions_root = sessions_root
        self.memory_dir = Path(memory_dir or self.campaign.memory_dir)
        registered = hist.registered_runs(self.runs_root)
        if plan.target_run not in registered:
            raise ValueError(f"target_run {plan.target_run} is not a registered run of campaign {self.campaign.name}")
        loaded = {r: p for r, p in (packages or {}).items() if r in registered}
        with camp.activated(self.campaign):
            for run in registered:
                if run not in loaded:
                    loaded[run] = load_run(hist.run_folder(self.runs_root, run), self.dataset)
        self.history = hist.build_history(self.dataset, self.runs_root, registered, loaded)
        self.strategies = strat.load(self.campaign.solver_dir)
        self._forbidden_from = forbidden_from
        self._init_selection(plan, loaded)

    def _init_selection(self, plan, loaded):
        self.parents = {e["strategy"]: e["based_on"] for e in self.strategies["strategies"]}
        full = hist.select_evidence(self.history, plan.target_run, plan.max_successes, plan.max_controls, self.parents)
        targets = {t["uid"]: t for t in full["targets"]}
        order = sorted(targets) if plan.uids == "all" else list(plan.uids)
        unknown = [u for u in order if u not in targets]
        if unknown:
            raise ValueError(f"Not Train failures of {plan.target_run}: {', '.join(u[:8] for u in unknown)}")
        if not order:
            raise ValueError(f"{plan.target_run} has no evaluated Train failures to analyse")
        self.evidence = {uid: targets[uid] for uid in order}
        self._runs = {uid: [plan.target_run] + [i["run_id"] for i in
                                                 targets[uid]["selected_successes"] + targets[uid]["selected_controls"]]
                      for uid in order}
        self.involved_runs = tuple(dict.fromkeys(r for uid in order for r in self._runs[uid]))
        incomplete = [r for r in self.involved_runs if loaded[r]["state"] != "complete"]
        if incomplete:
            raise ValueError(f"Analysis requires complete runs: {', '.join(incomplete)}")
        self.packages = {r: loaded[r] for r in self.involved_runs}
        facts = {r: run_rows(hist.run_folder(self.runs_root, r), self.packages[r], self.dataset)
                 for r in self.involved_runs}
        self.target_correct = sorted(u for u, info in self.history["uids"].items()
                                     if info["outcomes"][plan.target_run]["outcome"] == "correct")
        self.census = {
            "format": "targeted-census-v1", "baseline": plan.target_run, "split": "train",
            "configs": {r: self.packages[r]["config"] for r in self.involved_runs},
            "uids": {uid: {"group": "target_" + targets[uid]["target_outcome"],
                           "reference": hist.reference_group(targets[uid]["reference"]),
                           "runs": {r: facts[r][uid] for r in self._runs[uid]}} for uid in order}}
        self.selection = {
            "format": "targeted-selection-v1", "target_run": plan.target_run, "call_order": order,
            "uids_requested": plan.uids if plan.uids == "all" else list(plan.uids),
            "selector": {k: full[k] for k in ("format", "caps", "policy", "strategy_parents",
                                              "complementary_correct", "run_sources")},
            "unselected_failures": sorted(set(targets) - set(order)), "evidence": self.evidence}
        self.planned_calls = len(order) + 1
        if self.planned_calls > plan.max_calls:
            raise ValueError(f"Planned calls ({self.planned_calls}) exceed agent.max_calls ({plan.max_calls})")
        from .staging import forbidden_uids
        self.forbidden = forbidden_uids(self.dataset, self._forbidden_from)
        self.analyst = instruction_text("targeted-analyst")
        self.synthesis_instructions = instruction_text("targeted-synthesis")
        self.instructions, self.instructions_version = self.analyst
        self.uid_schema, self.context_files = TARGETED_FINDING_SCHEMA, {}

    def runs_for(self, uid):
        return self._runs[uid]

    def foreign_files(self):
        return self.campaign.foreign_files()

    # -- staging -------------------------------------------------------------------------------------
    def stage(self, staging):
        if staging.exists():
            raise ValueError(f"Staging directory already exists: {staging}")
        staging.mkdir(parents=True)
        stager = Stager(staging)
        for uid in self.selection["call_order"]:
            stage_uid(stager, uid, self._runs[uid], self.dataset, self.census, self.packages, self.runs_root)
            self._stage_uid_extra(stager, uid)
        for run in self.involved_runs:
            used = {a["snapshot"] for a in self.packages[run]["attempts"] if a["split"] == "train" and not a["companion"]}
            stage_run_shared(stager, run, hist.run_folder(self.runs_root, run), self.packages[run], self.census, used)
        for relative, data, transform in self._context():
            stager.write(f"shared/context/{relative}", data, "derived", None, transform)
        tool = Path(__file__).resolve().parent / "citecheck.py"
        stager.write(CITATION_TOOL, tool.read_bytes(), repo_relative(tool), sha(tool.read_bytes()),
                     "copy:controller-citation-tool")
        (staging / "synthesis").mkdir()
        return stager.entries

    def _stage_uid_extra(self, stager, uid):
        row = {run: {k: self.history["runs"][i][k] for k in ("harness", "model", "effort")}
               | {"outcome": cell["outcome"], "answer": cell["answer"]}
               for i, (run, cell) in enumerate(self.history["uids"][uid]["outcomes"].items())}
        stager.write(f"uids/{uid}/evidence.json", dumps({"selection": self.evidence[uid], "all_runs": row}),
                     "derived", None, "derived:historical-selection-and-outcome-row")

    def _overview(self, snapshot, selection):
        """History overview restricted to this campaign: catalog, strategies, memory (when read) and experiments."""
        data = dict(self.history, strategies=self.strategies)
        extras = [("strategies", strat.strategies_markdown)]
        if snapshot is not None:
            data["memory"] = {"lessons": snapshot["lessons"]}
            extras.append(("memory", mem.memory_markdown))
        data["experiments"] = hist.experiment_history(self.campaign.plans_dir, self.sessions_root)
        extras.append(("experiments", hist.experiments_markdown))
        data["campaign_experiments"] = camp.experiments(self.campaign)
        extras.append(("campaign_experiments", camp.experiments_markdown))
        return hist.history_markdown(data, selection, extras).encode("utf-8")

    def _context(self):
        """Read-only context shared by every call. Lessons appear only when memory.read is on."""
        snapshot = mem.snapshot(self.memory_dir) if self.plan.memory_read else None
        overview = self._overview(snapshot, self._overview_selection())
        files = [("history.md", overview, "derived:history-overview"),
                 ("strategies.json", dumps(self.strategies), "copy:solver/strategies.json")]
        target = self.history["runs"][[r["run_id"] for r in self.history["runs"]].index(self.plan.target_run)]["harness"]
        files += self._prompt_files(target)
        if snapshot is not None:
            files.append(("memory.json", dumps(snapshot), "copy:memory-snapshot"))
        files.append(("prior_hypotheses.json", dumps(self._prior_hypotheses()), "derived:prior-session-hypotheses"))
        files.append(("campaign_experiments.json", dumps({"experiments": camp.experiments(self.campaign)}),
                      "copy:campaign-experiments"))
        self.context_files = {"history.json": hist.encode(self.history), "history.md": overview,
                              "strategies.json": dumps(self.strategies),
                              "memory_snapshot.json": dumps(snapshot or {"memory_read": False})}
        return files

    def _overview_selection(self):
        return hist.select_evidence(self.history, self.plan.target_run, self.plan.max_successes,
                                    self.plan.max_controls, self.parents)

    def _prompt_files(self, target):
        """Prompts of this campaign's strategies, diffs against the target's, and task instructions."""
        files = []
        prompts = {e["strategy"]: self.campaign.prompt_text(e["strategy"]) for e in self.strategies["strategies"]}
        for name, text in prompts.items():
            files.append((f"prompts/{name}.txt", text.encode("utf-8"), "copy:solver-prompt"))
            if name != target:
                diff = "".join(difflib.unified_diff(prompts[target].splitlines(True), text.splitlines(True),
                                                    f"{target}.txt", f"{name}.txt"))
                files.append((f"prompt_diffs/{target}_vs_{name}.diff", diff.encode("utf-8"), "derived:prompt-diff"))
        for name in prompts:  # task instructions are part of each campaign strategy
            files.append((f"prompts/{name}.task-instructions.txt",
                          self.campaign.task_instructions(name).encode("utf-8"), "copy:solver-task-instructions"))
        return files

    def _prior_hypotheses(self):
        return prior_hypotheses(self.sessions_root)

    def save_context(self, directory):
        folder = directory / "context"
        folder.mkdir(exist_ok=True)
        for name, data in self.context_files.items():
            atomic_bytes(folder / name, data)
        atomic_bytes(folder / "selection.json", encode(self.selection))

    def write_synthesis_base(self, staging):
        atomic_bytes(staging / "synthesis" / "census.json", encode(self.census))
        atomic_bytes(staging / "synthesis" / "evidence_selection.json", encode(self.selection))

    def synthesis_probe_denied(self, staging):
        return []  # synthesis may read every staged trace; denial is checked outside staging

    # -- prompts -------------------------------------------------------------------------------------
    def _header(self):
        p = self.plan
        direction = getattr(p, "research_direction", None)
        return (f"Plan objective (user guidance):\n\n{p.body}\n- Campaign: {self.campaign.name}\n"
                f"- Objective: {p.objective}\n- Approach: {p.approach}\n"
                f"- Research direction: {direction or 'none (use your best judgment)'}\n")

    def uid_prompt(self, uid, staging, python):
        scopes = uid_scopes(uid)
        record = json.loads((staging / "uids" / uid / "record.json").read_bytes())
        ev = self.evidence[uid]
        context = sorted(p.relative_to(staging).as_posix() for p in (staging / "shared" / "context").rglob("*")
                         if p.is_file())
        compared = ev['selected_successes'] + ev['selected_controls']
        alone = ("" if compared else "\n- No other run of this campaign is available for comparison on this question. "
                 "Diagnose from the source and the target's trace alone; the absence of a historical success does "
                 "not mean no improvement is possible. Use general knowledge of financial reasoning and agent design "
                 "to describe a plausible general behaviour change, marked as untested.")
        return f"""# Task: diagnose one Train failure of the target run against historical evidence

{self._header()}
## This call

- UID: {uid}
- Target run: {self.plan.target_run} ({ev['target']['harness']}, {ev['target']['model']}, {ev['target']['effort']}); \
target outcome: {ev['target_outcome']}
- Runs to diagnose: {', '.join(self._runs[uid])}
- Reference category: {hist.reference_group(ev['reference'])} (apply the reference-quality policy)
- Outcome tags (outcomes only, not causes): {', '.join(ev['tags']) or 'none'}
- Selected comparisons (each differs from the target in the named dimensions):
```json
{json.dumps([{k: i[k] for k in ('run_id', 'comparison', 'outcome', 'answer', 'reason')}
             for i in compared], ensure_ascii=False, indent=2)}
```{alone}
- Deterministic scorer facts per run (authoritative for scoring; you may dispute the reference, not the scorer):
```json
{json.dumps(self.census['uids'][uid], ensure_ascii=False, indent=2)}
```
- uids/{uid}/evidence.json: this selection and the outcome of every historical run on this question.
- Shared context (read-only): {', '.join(context)}
- Staging root: {staging}
- Readable folders (staging-relative): {', '.join(scopes)}
- Python for reading and recomputation: {python_usage(python)}

Files you may read under uids/{uid} (cite these paths exactly):
{file_inventory(staging, [f'uids/{uid}'])}

Each run's attempts are under uids/{uid}/runs/<run>/attempts/<attempt>/ (answer.json, codex_events.jsonl,
invocation.json, task.json); the census gives each run's scored attempt and snapshot. Solver snapshots are under
shared/runs/<run>/snapshots/<snapshot-id>/.

uids/{uid}/record.json structure (JSON pointers for citations):
{record_outline(record)}

{NOTATION}
{citation_tool_usage(staging, uid, python)}
Primary categories: {', '.join(CATEGORIES)}. Use null primary_category for a clean success.
case_type classifies the target's miss: {', '.join(CASE_TYPES)}. reasoning_soundness judges each run's visible work
independently of its scored verdict (flag correct answers reached through questionable reasoning). Give one contrast
per comparison run. recommendation: {', '.join(RECOMMENDATIONS)}.

Return only the JSON object required by the output schema, with exactly one entry in runs per run to diagnose.
"""

    def synthesis_call(self, staging, python, session_id):
        p = self.plan
        memory_line = ("Memory is enabled: shared/context/memory.json holds the active lessons with versions. "
                       + ("Your proposed_memory_updates are validated and applied by the controller."
                          if p.memory_write else "memory.write is off: proposed updates are recorded, not applied.")
                       if p.memory_read else "Memory is disabled for this session: no lessons are provided. "
                       "Return an empty proposed_memory_updates list.")
        prompt = f"""# Task: consolidate targeted findings into general proposals and selective memory updates

{self._header()}
## Inputs

- Target run: {p.target_run}. Reviewed questions: {', '.join(self.selection['call_order'])}
- This session's ID (for evidence references to its established findings): {session_id}
- {memory_line}
- At most {p.max_hypotheses} proposals; an empty list is valid.
- Regression controls must be Train UIDs the target answers correctly (see shared/context/history.md); give the
  full UID or its 8-character prefix as shown there.
- Staging root: {staging}
- Readable folders: {', '.join(self.synthesis_scopes)}
- Python for reading: {python_usage(python)}

Files:
{file_inventory(staging, ['synthesis', 'shared/context'])}
- uids/<uid>/...: staged records and traces of the reviewed questions (open selectively).

## Limits

- summary_markdown: at most {SUMMARY_TARGET:,} characters. Every string at most {LIMITS['string']:,} characters and
  every list at most {LIMITS['array']} items; an output over a limit is rejected as a whole and costs a call.
- Lesson text at most {mem.MAX_TEXT} characters, support at most {mem.MAX_SUPPORT}, 1-{mem.MAX_EVIDENCE} evidence
  references. Each evidence entry sets either run (+ optional uid), or strategy, or session + finding + status
  "established"; unused fields are null. For retire and skip, give an empty lesson (empty strings and lists).

Return only the JSON object required by the output schema.
"""
        return TARGETED_SYNTHESIS_SCHEMA, prompt, self.synthesis_instructions

    # -- judging -------------------------------------------------------------------------------------
    def assess(self, finding, uid, staging):
        result = assess_finding(finding, uid, self._runs[uid], staging, uid_scopes(uid), self.census["uids"][uid],
                                schema=TARGETED_FINDING_SCHEMA)
        others = set(self._runs[uid]) - {self.plan.target_run}
        if {c["run_id"] for c in finding["contrasts"]} - others:
            raise ValueError("contrasts may only name the selected comparison runs")
        return result

    def _resolve_control(self, proposal_id, control):
        """A regression control as a full Train UID the target answers correctly. history.md shows UIDs as
        8-character prefixes, so a unique prefix of at least 8 characters is accepted and expanded."""
        hits = [u for u in self.target_correct if u == control or (len(control) >= 8 and u.startswith(control))]
        if len(hits) != 1:
            raise ValueError(f"{proposal_id}: regression control {control!r} must be a Train UID (or a unique prefix of "
                             "at least 8 characters) that the target answers correctly")
        return hits[0]

    def assess_synthesis(self, output, established):
        errors = validate(TARGETED_SYNTHESIS_SCHEMA, output)
        if errors:
            raise ValueError("; ".join(errors[:8]))
        proposals, reviewed = output["proposals"], set(self.selection["call_order"])
        if len(proposals) > self.plan.max_hypotheses:
            raise ValueError(f"{len(proposals)} proposals exceed the plan limit {self.plan.max_hypotheses}")
        if len({p["id"] for p in proposals}) != len(proposals):
            raise ValueError("proposal IDs must be unique")
        answers = self._reference_strings()
        annotated = []
        for p in proposals:
            if set(p["supporting_uids"]) - established:
                raise ValueError(f"{p['id']}: supporting UIDs must have established findings")
            if p["kind"] == "exploitation" and not p["supporting_uids"]:
                raise ValueError(f"{p['id']}: an exploitation proposal needs established supporting findings; "
                                 "label untested ideas without them as exploration")
            for ref in p["historical_evidence"]:
                if ref["uid"] not in reviewed or ref["run_id"] not in self._runs[ref["uid"]]:
                    raise ValueError(f"{p['id']}: historical evidence must name a reviewed UID and one of its runs")
            controls = [self._resolve_control(p["id"], c) for c in p["regression_controls"]]
            text = " ".join((p["proposed_text"], p["behaviour_change"], p["title"]))
            if HEX.search(text) or any(a in text for a in answers):
                raise ValueError(f"{p['id']}: proposal text contains a question ID or reference answer")
            groups = Counter(self.census["uids"][u]["reference"] for u in p["supporting_uids"])
            annotated.append({**p, "regression_controls": controls,
                              "supporting_reference_groups": dict(sorted(groups.items())),
                              "verified_support": sum(v for g, v in groups.items() if g.startswith("verified"))})
        for c in output["conclusions"]:
            if set(c["supporting_uids"]) - reviewed:
                raise ValueError("conclusions may cite only reviewed UIDs")
        return annotated

    def _reference_strings(self):
        """Reference answers of the reviewed questions (to catch answer leakage into proposed guidance)."""
        found = set()
        for uid in self.selection["call_order"]:
            record = self.dataset["train", uid]
            for value in (record["qa"].get("answer"), record["review"].get("answer"),
                          *(a.get("answer") for a in record["review"].get("alternatives") or [])):
                text = str(value) if value is not None else ""
                if len(re.sub(r"\D", "", text)) >= 3:
                    found.add(text)
        return found

    def accept_synthesis(self, session, state, output, inputs):
        established = {u for u in self.selection["call_order"] if state["uids"][u]["finding_status"] == "established"}
        proposals = self.assess_synthesis(output, established)
        analysis = session.dir / "analysis"
        atomic_json(analysis / "synthesis_output.json", output)
        atomic_json(analysis / "proposals.json", {"proposals": proposals,
                                                  "note": "Predictions to test, not realized improvements."})
        updates = [memory_proposal(u) for u in output["proposed_memory_updates"]]
        current = {session.id: {"split": "train", "established": sorted(established)}}
        ctx = mem.build_context(self.runs_root, self.dataset, self.sessions_root, self.campaign.solver_dir,
                                current=current)
        origin = {"session": session.id, "split": "train", "actor": "synthesis",
                  "instructions_version": self.synthesis_instructions[1]}
        if not self.plan.memory_read and updates:
            results, applied = [{"op": u["op"], "status": "rejected", "errors": ["memory disabled"]} for u in updates], False
        else:
            results = mem.apply(self.memory_dir, updates, ctx, origin, write=self.plan.memory_write)
            applied = self.plan.memory_write
        atomic_json(analysis / "memory_updates.json", {"applied_to_memory": applied, "memory_dir": str(self.memory_dir),
                                                       "proposed": output["proposed_memory_updates"], "results": results})

    # -- reports -------------------------------------------------------------------------------------
    def write_reports(self, session_dir, state):
        write_targeted_reports(session_dir, self, state)

    def check_details(self):
        return {"mode": "targeted", "campaign": self.campaign.name, "target_run": self.plan.target_run,
                "objective": self.plan.objective,
                "approach": self.plan.approach, "involved_runs": list(self.involved_runs),
                "evidence": {u: {"reference": self.census["uids"][u]["reference"], "runs": self._runs[u]}
                             for u in self.selection["call_order"]},
                "unselected_failures": self.selection["unselected_failures"],
                "instructions": {"analyst": self.analyst[1], "synthesis": self.synthesis_instructions[1]}}


def prior_hypotheses(sessions_root):
    """Hypotheses and proposals of earlier Train sessions under one sessions root (one campaign)."""
    found = {}
    root = Path(sessions_root) if sessions_root else None
    for folder in sorted(root.iterdir()) if root and root.is_dir() else []:
        analysis = folder / "analysis"
        findings = analysis / "findings.json"
        if not findings.is_file() or json.loads(findings.read_text(encoding="utf-8")).get("split") != "train":
            continue
        entry = {}
        for name in ("hypotheses", "proposals"):
            path = analysis / f"{name}.json"
            if path.is_file():
                entry[name] = json.loads(path.read_text(encoding="utf-8"))[name]
        if entry:
            found[folder.name] = entry
    return {"note": "Hypotheses and proposals of earlier Train sessions: predictions, not tested results.",
            "sessions": found}


def _load(path):
    return json.loads(path.read_bytes()) if path.is_file() else None


def write_targeted_reports(session_dir, ctx, state):
    analysis = session_dir / "analysis"
    analysis.mkdir(exist_ok=True)
    per_uid = {uid: _load(analysis / "per_uid" / f"{uid}.json") for uid in ctx.selection["call_order"]}
    reviewed = [r for r in per_uid.values() if r]
    findings = {"format": "targeted-findings-v1", "session_id": state["session_id"], "target_run": ctx.plan.target_run,
                "runs": list(ctx.involved_runs), "split": "train", "deep_reviewed": len(reviewed),
                "established": sorted(r["uid"] for r in reviewed if r["status"] == "established"),
                "unverified": sorted(r["uid"] for r in reviewed if r["status"] == "unverified"),
                "pending": sorted(u for u, r in per_uid.items() if r is None), "findings": reviewed}
    atomic_json(analysis / "findings.json", findings)
    atomic_json(analysis / "citation_corrections.json", {
        "corrections": [{"uid": r["uid"], "checker_version": r.get("checker_version"), **c}
                        for r in reviewed for c in r.get("corrections", [])]})
    usage = _usage(state, session_dir)
    atomic_json(analysis / "usage_summary.json", {"analysis_agent": usage, "financial_solver_calls": 0})
    p = ctx.plan
    lines = [f"# Targeted error analysis: {p.target_run} (Train)", "",
             f"Session `{state['session_id']}` · plan SHA-256 `{state['plan_sha256'][:16]}…` · status **{state['status']}**",
             f"Objective: {p.objective}", f"Approach: {p.approach}",
             f"Analysis agent: {p.model} / {p.effort} · calls started {state['budget']['calls_started']} of "
             f"{state['budget']['max_calls']} · new financial solver calls 0 · memory read "
             f"{'on' if p.memory_read else 'off'}, write {'on' if p.memory_write else 'off'}",
             f"Instructions: {ctx.analyst[1]} (analyst), {ctx.synthesis_instructions[1]} (synthesis)",
             f"Isolation: {state.get('isolation', 'not verified')}", "",
             "## Per-question findings", "",
             "| UID | Reference | Target | Status | Case type | Recommendation | Contrasts (run: attribution) |",
             "|---|---|---|---|---|---|---|"]
    for uid in ctx.selection["call_order"]:
        record, row = per_uid[uid], ctx.census["uids"][uid]
        if not record:
            lines.append(f"| `{uid[:8]}` | {row['reference']} | {row['group']} | pending | | | |")
            continue
        f = record["finding"]
        contrasts = "; ".join(f"{c['run_id']} [{c['comparison']}]: {c['attribution']}" for c in f["contrasts"])
        lines.append(f"| `{uid[:8]}` | {row['reference']} | {row['group']} | {record['status']} | {f['case_type']} | "
                     f"{f['recommendation']} | {contrasts} |")
    proposals = _load(analysis / "proposals.json")
    if proposals:
        lines += ["", "## Proposals (predictions to test, not realized improvements)", ""]
        if not proposals["proposals"]:
            lines.append("No supported proposal.")
        for x in proposals["proposals"]:
            lines += [f"### {x['id']}: {x['title']} ({x.get('kind', 'exploitation')})", "",
                      f"- Behaviour change: {x['behaviour_change']}",
                      f"- Target: {x['change_target']}; existing guidance: {x['existing_guidance']} ({x['overlap_note']})",
                      f"- Proposed text: {x['proposed_text']}", f"- Prior work: {x['prior_work_note']}",
                      f"- Supporting UIDs: {', '.join(u[:8] for u in x['supporting_uids'])} "
                      f"(reference groups {x['supporting_reference_groups']}; verified support {x['verified_support']})",
                      f"- Regression risk: {x['regression_risk']}", f"- Falsification: {x['falsification_test']}",
                      f"- Confidence: {x['confidence']}", ""]
    updates = _load(analysis / "memory_updates.json")
    if updates:
        lines += ["## Memory updates", "",
                  f"Applied to memory: {'yes' if updates['applied_to_memory'] else 'no'}", ""]
        for result in updates["results"]:
            lines.append(f"- {result['op']} {result.get('id') or ''}: {result['status']}"
                         + (f" ({'; '.join(result['errors'])})" if result.get("errors") else ""))
    output = _load(analysis / "synthesis_output.json")
    if output:
        lines += ["", "## Conclusions", ""] + [f"- ({c['kind']}) {c['statement']}" for c in output["conclusions"]]
        lines += ["", "## Limitations", ""] + [f"- {item}" for item in output["limitations"]]
        lines += ["", "## Agent synthesis (model-written; verify against cited evidence)", "", output["summary_markdown"]]
        if output["embedded_instructions_observed"]:
            lines += ["", "## Embedded instructions reported by the agent", ""] + \
                     [f"- {x}" for x in output["embedded_instructions_observed"]]
    problems = [c for c in state["calls"] if c["status"] not in ("completed", "running")]
    if problems:
        lines += ["", "## Calls that did not produce an accepted result", "", "| Call | Attempt | Status | Detail |",
                  "|---|---:|---|---|"]
        lines += [f"| {c['kind']}{' `' + c['uid'][:8] + '…`' if c['uid'] else ''} | {c['attempt']} | {c['status']} | "
                  f"{c.get('error', '')} |" for c in problems]
    if state["messages"]:
        lines += ["", "## Controller messages", ""] + [f"- {m}" for m in state["messages"]]
    lines += ["", "## Analysis-agent usage", "", *usage_table(usage), ""]
    atomic_bytes(analysis / "summary.md", "\n".join(lines).encode("utf-8"))

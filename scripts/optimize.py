"""Plan-driven, Train-only optimizer: analysis sessions (analyze, targeted, review) and campaign sessions
(autonomous, experiment). --check (default) makes no model calls; --execute does."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from financial_agent_harness_lab.optimizer import controller, isolation
from financial_agent_harness_lab.optimizer.plan import PlanError, parse_plan


def shown(path):
    """Repository-relative form of a path inside the repository (absolute otherwise)."""
    path = Path(path)
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)


def concurrency_text(width):
    return ("UID reviews sequential" if width == 1 else
            f"up to {width} UID reviews at once, synthesis after all reviews")


def print_targeted(report):
    print(f"Targeted analysis of {report['target_run']} | Train | {len(report['evidence'])} question(s); "
          f"{len(report['unselected_failures'])} other failure(s) not selected")
    for key in ("objective", "approach"):
        print(f"{key.capitalize()}: {report[key]}")
    memory = report["memory"]
    print(f"Memory: read {'on' if memory['read'] else 'off'}, write {'on' if memory['write'] else 'off'} "
          f"({report['memory_dir']})")
    for uid, item in report["evidence"].items():
        print(f"  {uid} [{item['reference']}]: {', '.join(item['runs'])}")
    print(f"Instructions: analyst {report['instructions']['analyst']}; synthesis {report['instructions']['synthesis']}")
    print(f"Staged evidence: {report['staged_bytes']:,} bytes (synthesis may read all staged traces)")


def print_review(report):
    c = report["comparison"]
    print(f"Candidate review in campaign {report['campaign']}: {', '.join(report['candidate_runs'])} vs "
          f"{report['baseline_run']} | Train | {len(report['evidence'])} question(s)")
    print(f"Decision under review: {report['decision']['status']} ({report['decision']['reason']})")
    print(f"Verified: {c['verified']['gains']} gains, {c['verified']['losses']} losses, net {c['verified']['net']} "
          f"on {c['questions']} matched questions")
    for uid, item in report["evidence"].items():
        print(f"  {uid} [{item['reference']}]: {', '.join(item['runs'])}")
    print(f"Instructions: analyst {report['instructions']['analyst']}; synthesis {report['instructions']['synthesis']}")


def print_check(report, blocking):
    sel = report["selection"]
    print(f"Plan {report['plan']} (sha256 {report['plan_sha256'][:16]}...)")
    if report.get("mode") == "targeted":
        print_targeted(report)
        print_common(report, blocking)
        return
    if report.get("mode") == "review":
        print_review(report)
        print_common(report, blocking)
        return
    print(f"Runs: {' vs '.join(report['runs'])} | Train, matched {sum(report['counts'].values())} UIDs")
    for key in ("objective", "approach"):
        print(f"{key.capitalize()}: {report[key] or 'not stated'}")
    memory = report["memory"]
    print(f"Memory: read {'on' if memory['read'] else 'off'}, write {'on' if memory['write'] else 'off'} "
          "(pairwise mode neither reads nor writes memory)")
    for run, total in report["totals"].items():
        print(f"  {run}: reviewed {total['reviewed_correct']}/{total['questions']}, "
              f"original {total['original_correct']}/{total['questions']}")
    print("Transitions: " + ", ".join(f"{k} {v}" for k, v in report["counts"].items()))
    print(f"Selection (seed {sel['seed']}, Python {sel['python_version'].split()[0]}):")
    for group, uids in sel["selected"].items():
        print(f"  {group}: {sel['rationale'][group]} -> {', '.join(uids) or '-'}")
    omitted = {g: u for g, u in sel["omitted_by_truncation"].items() if u}
    if omitted:
        print(f"  omitted by max_deep_reviews truncation: {json.dumps(omitted)}")
    print_common(report, blocking)


def print_common(report, blocking):
    calls = report["planned_calls"]
    print(f"Planned analysis-agent calls: {calls['uid_reviews']} UID reviews + 1 synthesis = {calls['total']} "
          f"(max_calls {report['agent']['max_calls']}, retry allowance {calls['retry_allowance']}); "
          f"{concurrency_text(report['agent']['concurrency'])}; "
          f"timeout {report['agent']['timeout_seconds']} s per call; model {report['agent']['model']} / "
          f"{report['agent']['effort']}; financial solver calls 0")
    scan = report["scan"]
    print(f"Staging: {report['staged_files']} files; content scan of {scan['files_scanned']} files against "
          f"{scan['validation_uids']} Validation and {scan['companion_uids']} companion UIDs: "
          f"{len(report['scan_hits'])} hits")
    if report["probes"]:
        passed = sum(r["passed"] for r in report["probes"].values())
        print(f"Model-free sandbox probe: {passed}/{len(report['probes'])} scopes passed "
              f"({report['agent']['concurrency']} sandbox(es) at a time)")
        changes = report["probe_home_changes"] or {}
        touched = {k: v for k, v in changes.items() if v}
        print("  optimizer CODEX_HOME during the probes: " +
              ("; ".join(f"{k}: {', '.join(v[:5])}" for k, v in touched.items()) if touched else "unchanged"))
        for name, result in report["probes"].items():
            for failure in result.get("failures", []) + [{"missing": m} for m in result.get("missing_required", [])]:
                print(f"  {name}: {json.dumps(failure)}")
    print(f"Optimizer CODEX_HOME: {report['optimizer_home']}")
    for issue in report["optimizer_home_issues"]:
        print(f"  blocks --execute: {issue}")
    print(f"Sessions root: {shown(report['sessions_root'])}")
    print(f"Staging root: {report['staging_root']}")
    lengths = report["longest_paths"]
    if lengths["session"]:
        print(f"Longest session path: {lengths['session']} characters (extended-length paths; write test passed)")
    if lengths["staged"]:
        print(f"Longest staged path: {lengths['staged']} characters (limit 259)")
    for note in report["notes"]:
        print(f"Note: {note}")
    for item in blocking:
        print(f"BLOCKING: {item}")
    print("Check passed; no model calls were made." if not blocking else "Check failed; no model calls were made.")


def print_session(session, state):
    done = sum(u["status"] == "completed" for u in state["uids"].values())
    print(f"Session {state['session_id']}: {state['status']} | UID reviews {done}/{len(state['uids'])} | "
          f"synthesis {state['synthesis']['status']} | calls {state['budget']['calls_started']}/"
          f"{state['budget']['max_calls']} | security probe calls {state['budget']['security_probe_calls']}")
    folder = isolation.plain_path(session.dir)
    print(f"Artifacts: {folder}")
    print(f"Summary: {folder / 'analysis' / 'summary.md'}")
    for message in state.get("messages", []):
        print(f"Note: {message}")


def print_resume_check(session, state, notes, planned):
    print_session(session, session.load())
    print("Deterministic re-check (nothing written):" if notes else "Deterministic re-check: saved findings unchanged")
    for note in notes:
        print(f"  {note}")
    reviews = planned["uid_reviews"]
    print(f"--execute would make {planned['total']} analysis-agent call(s): {len(reviews)} UID review(s)"
          f"{' (' + ', '.join(u[:8] + '...' for u in reviews) + ')' if reviews else ''} + {planned['synthesis']} "
          f"synthesis; remaining budget {planned['remaining_budget']}")
    if planned["total"] > planned["remaining_budget"]:
        print("Not enough budget left in this session; start a new session from the plan instead.")


def show_history(target, max_successes, max_controls, out, campaign):
    from score import load_dataset
    from financial_agent_harness_lab.optimizer import campaign as camp, history as hist, memory, strategies
    dataset = load_dataset()
    extras = [("strategies", strategies.strategies_markdown), ("memory", memory.memory_markdown),
              ("experiments", hist.experiments_markdown)]
    folders = campaign.run_folders()
    data = hist.build_history(dataset, folders, list(folders), camp.load_packages(campaign, dataset))
    data["strategies"] = strategies.load(campaign.solver_dir)
    memory_dir, plans_dir, sessions = campaign.memory_dir, campaign.plans_dir, campaign.sessions_dir
    data["campaign_experiments"] = camp.experiments(campaign)
    extras.append(("campaign_experiments", camp.experiments_markdown))
    if target is None:
        target = camp.incumbent(campaign)["run"]
    elif target not in folders:
        raise ValueError(f"Run {target} is not part of campaign {campaign.name}")
    parents = {e["strategy"]: e["based_on"] for e in data["strategies"]["strategies"]}
    selection = None if target is None else hist.select_evidence(data, target, max_successes, max_controls,
                                                                 parents)
    data["memory"], _ = memory.read(memory_dir)
    data["experiments"] = hist.experiment_history(plans_dir, sessions)
    text = hist.history_markdown(data, selection, extras)
    if out is None:
        print(text, end="")
        return
    out.mkdir(parents=True, exist_ok=True)
    for name, payload in (("history.json", hist.encode(data)), ("selection.json", hist.encode(selection)),
                          ("history.md", text.encode("utf-8"))):
        (out / name).write_bytes(payload)
    print(f"Wrote history.json, selection.json and history.md to {out.resolve()} "
          f"({len(data['runs'])} runs, {len(selection['targets']) if selection else 0} target UIDs for "
          f"{target or 'no incumbent run yet'}); no model calls.")


def memory_command(apply_file, campaign):
    """Validate (and optionally apply a JSON list of proposals to) a campaign's memory; no model calls."""
    from score import load_dataset
    from financial_agent_harness_lab.optimizer import memory
    directory = campaign.memory_dir
    ctx = memory.campaign_context(campaign, load_dataset())
    if apply_file:
        proposals = json.loads(apply_file.read_text(encoding="utf-8"))
        if not isinstance(proposals, list):
            raise ValueError("The proposals file must hold a JSON list")
        for entry in memory.apply(directory, proposals, ctx, {"session": None, "actor": "owner", "split": "train"}):
            print(f"{entry['status']}: {entry['op']} {entry['id'] or ''} {'; '.join(entry['errors'])}".rstrip())
    report = memory.check(directory, ctx)
    data, _ = memory.read(directory)
    print("\n".join(memory.memory_markdown(data)).strip())
    print(f"Memory {directory}: {report['lessons']} active lessons, {report['changes']} change-log entries, "
          f"sha256 {report['sha256'] or '-'}")
    for item in report["unavailable"]:
        print(f"Unavailable evidence: {item}")
    for item in report["errors"]:
        print(f"ERROR: {item}")
    if report["errors"]:
        raise SystemExit(1)


# --------------------------------------------------------------------------------------------- campaigns
CAMPAIGN_MODES = ("autonomous", "experiment")


def load_campaign(name):
    from financial_agent_harness_lab.optimizer import campaign as camp
    return camp.load(name) if name else None


def plan_mode(path):
    return parse_plan(Path(path).read_bytes()).mode


def init_campaign(args):
    from financial_agent_harness_lab.optimizer import campaign as camp
    created = camp.init_campaign(args.init_campaign, args.seed, description=args.description,
                                 solver_model=args.solver_model, solver_effort=args.solver_effort,
                                 agent_model=args.agent_model, agent_effort=args.agent_effort,
                                 past_campaigns=args.past_campaigns, evaluation_mode=args.evaluation_mode)
    solver, agent_model, agent_effort = created.config["solver"], args.agent_model, args.agent_effort
    print(f"Initialized campaign {created.name} at {shown(created.root)}/")
    print(f"  seed {created.config['initialized_from']['seed']}: its prompt and task instructions copied exactly "
          f"as strategy {camp.SEED_HARNESS}; memory, change log, experiments and runs empty")
    print(f"  the first loop iteration runs {camp.SEED_HARNESS} on all Train questions; that run becomes the incumbent")
    print(f"  default evaluation policy: {args.evaluation_mode} (a plan's evaluation.mode overrides it)")
    print(f"  fixed: solver {solver['model']} / {solver['effort']}; optimizer agents {agent_model} / {agent_effort}")
    if created.past_campaigns():
        print(f"  past campaigns readable by the planner and implementer (read-only): "
              f"{', '.join(created.past_campaigns())}")
    print(f"  next: write a plan under {shown(created.plans_dir)}/ and run "
          f"scripts/optimize.py --plan <plan> --check")


def verify_runs(campaign):
    """Model-free check of every run package in a campaign: evidence catalogue and saved scores."""
    from financial_agent_harness_lab.optimizer import campaign as camp
    from financial_agent_harness_lab.run_format import load_run
    from score import evaluate, load_dataset, read
    dataset, failures = load_dataset(), []
    problems = campaign.check()
    with camp.activated(campaign):
        for run, folder in campaign.run_folders().items():
            try:
                package = load_run(folder, dataset)
                state, scored = package["state"], "-"
                if state == "complete":
                    result, _ = evaluate(folder, dataset, True)
                    scored = "match" if read(folder / "scores.json") == result else "DIFFER"
                    if scored != "match":
                        failures.append(f"{run}: stored scores differ")
                print(f"{run}: {state}; {package['counts']['selected']} selected attempts; scores {scored}")
            except (OSError, ValueError, KeyError) as exc:
                failures.append(f"{run}: {exc}")
                print(f"{run}: FAILED ({exc})")
    for item in problems + failures:
        print(f"ERROR: {item}")
    print(f"Campaign {campaign.name}: {len(campaign.run_folders())} run packages verified; "
          f"{'all checks passed' if not problems + failures else 'checks FAILED'}; no model calls")
    if problems or failures:
        raise SystemExit(1)


def print_campaign_check(report, blocking):
    b, c = report["budget"], report["costs"]
    print(f"Plan {report['plan']} (sha256 {report['plan_sha256'][:16]}...)")
    print(f"Campaign {report['campaign']} | mode {report['mode']} | Train only")
    print(f"Objective: {report['objective']}")
    print(f"Research direction: {report['research_direction'] or 'none (planner judgment)'}")
    allowed = [k for k, v in report["allowed_changes"].items() if v]
    print(f"Allowed changes: {', '.join(allowed)}; fixed: "
          f"{', '.join(k for k, v in report['allowed_changes'].items() if not v)}")
    print(f"Solver (fixed): {report['solver']['model']} / {report['solver']['effort']}; agents: "
          f"{report['agent']['model']} / {report['agent']['effort']}, timeout {report['agent']['timeout_seconds']} s, "
          f"concurrency {report['agent']['concurrency']}")
    m = report["memory"]
    print(f"Memory: read {'on' if m['read'] else 'off'}, write {'on' if m['write'] else 'off'} "
          f"({m['lessons']} active lessons in the campaign memory)")
    inc = report["incumbent"]
    if inc["run"] is None:
        print(f"Incumbent: {inc['harness']} has no run yet (the first iteration runs it on all Train questions)")
    else:
        print(f"Incumbent: {inc['run']} ({inc['harness']}): reviewed {report['incumbent_score']['reviewed_correct']}/"
              f"{report['incumbent_score']['questions']}; by reference "
              + ", ".join(f"{g} {v['correct']}/{v['questions']}" for g, v in report["incumbent_by_reference"].items()))
    print(f"Campaign runs visible: {', '.join(report['runs']) or 'none'}; strategies: {', '.join(report['strategies'])}")
    sc = report["screening_cohort"]
    print(f"Incumbent failures: {report['incumbent_failures']}; screening cohort {sc['uids']} questions "
          f"({sc['targets']} failures + {sc['controls']} correct controls)")
    print(f"Budget: {b['max_iterations']} iterations, {b['max_agent_calls']} agent calls, {b['max_solver_tasks']} "
          f"solver tasks, {b['max_full_evaluations']} full Train evaluations, patience {b['patience']}")
    print("Maximum cost per action (agent calls / solver tasks / full evaluations):")
    print(f"  planner decision: {c['planner']['agent_calls']} / 0 / 0")
    print(f"  investigate: {c['investigate']['agent_calls']} / 0 / 0")
    e = c["experiment"]
    if "then_if_first_run_gains" in e:
        more = e["then_if_first_run_gains"]
        print(f"  experiment (full evaluation): {e['agent_calls']} / {e['solver_tasks']} / {e['full_evaluations']}, "
              f"plus {more['solver_tasks']} / {more['full_evaluations']} while the candidate's mean verified gain "
              "is positive")
    else:
        print(f"  experiment: {e['agent_calls']} / {e['solver_tasks']} / 0, plus "
              f"{e['then_if_screening_passes']['solver_tasks']} / 1 if screening passes")
    print(f"  evaluate full: {c['evaluate_full']['agent_calls']} / {c['evaluate_full']['solver_tasks']} / 1; "
          f"screening: {c['evaluate_screening']['agent_calls']} / {c['evaluate_screening']['solver_tasks']} / 0")
    print(f"Planner context: {len(report['planner_context_files'])} files, {report['planner_context_bytes']:,} bytes; "
          f"scan of {report['scan']['files_scanned']} files: {len(report['scan_hits'])} Validation/companion hits")
    probe = report["probe"]
    if probe is not None:
        print(f"Model-free sandbox probe (planner scope): {'passed' if probe['passed'] else 'FAILED'}")
        for failure in probe.get("failures", []):
            print(f"  {json.dumps(failure)}")
    print(f"Sessions root: {shown(report['sessions_root'])}")
    for note in report["notes"]:
        print(f"Note: {note}")
    for item in blocking:
        print(f"BLOCKING: {item}")
    print("Check passed; no model calls or solver runs were made." if not blocking else
          "Check failed; no model calls or solver runs were made.")


def print_campaign_session(session, state, lctx):
    from financial_agent_harness_lab.optimizer import loop
    used = loop.usage(state, lctx)
    print(f"Campaign session {state['session_id']}: {state['status']}"
          + (f" ({state['stop_reason']})" if state.get("stop_reason") else ""))
    print(f"Iterations {used['iterations']}/{state['limits']['max_iterations']} | agent calls {used['agent_calls']}/"
          f"{state['limits']['max_agent_calls']} | solver tasks {used['solver_tasks']}/{state['limits']['max_solver_tasks']}"
          f" | full evaluations {used['full_evaluations']}/{state['limits']['max_full_evaluations']}")
    print(f"Incumbent: {state['incumbent']['run'] or 'no run yet'} ({state['incumbent']['harness']})")
    for it in state["iterations"]:
        print(f"  {it['n']:>2} {it.get('action') or '-':<12} {it['status']:<9} "
              f"{((it.get('outcome') or {}).get('summary') or '')[:150]}")
    folder = isolation.plain_path(session.dir)
    print(f"Summary: {folder / 'summary.md'}")
    print(f"Stop gracefully: create the file {folder / 'STOP'} (the session stops after the current step)")


def solver_runtime_factory():
    cache = {}

    def get():
        if "rt" not in cache:
            from financial_agent_harness_lab.runtime import options, preflight
            cache["rt"] = preflight(options(), None)
        return cache["rt"]
    return get


def campaign_main(args, campaign):
    from financial_agent_harness_lab.optimizer import loop
    if args.plan and not args.execute:
        report, blocking = loop.check(args.plan, campaign=campaign)
        print_campaign_check(report, blocking)
        raise SystemExit(1 if blocking else 0)
    if args.resume and not args.execute:
        session, lctx = loop.open_(args.resume, campaign=campaign)
        print_campaign_session(session, session.load(), lctx)
        return
    runtime = controller.discover_runtime()
    if args.plan:
        report, blocking = loop.check(args.plan, campaign=campaign)
        if blocking:
            print_campaign_check(report, blocking)
            raise SystemExit(1)
        session, lctx = loop.create(args.plan, campaign=campaign)
        print(f"Created campaign session {session.id}")
    else:
        session, lctx = loop.open_(args.resume, campaign=campaign)
    try:
        state = loop.run(session, lctx, runtime, solver_runtime_factory())
    finally:
        print_campaign_session(session, session.load(), lctx)
    if state["status"] not in ("stopped", "complete"):
        print(f"Resume with: .\\.venv\\Scripts\\python.exe -B scripts/optimize.py --resume "
              f"'{isolation.plain_path(session.dir)}' --execute")
        raise SystemExit(1)


def is_campaign_reference(reference, campaign):
    from financial_agent_harness_lab.optimizer import loop
    path = Path(reference)
    if not (path.is_absolute() or len(path.parts) > 1):
        if campaign is None:
            return False
        path = campaign.sessions_dir / reference
    return loop.is_campaign_session(isolation.long_path(path) if path.is_absolute() else path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--plan", type=Path)
    target.add_argument("--resume", metavar="SESSION", help="Session ID under the sessions root, or a session path")
    target.add_argument("--history", metavar="TARGET_RUN", nargs="?", const="",
                        help="Model-free Train-only overview of the campaign's runs and the historical-success "
                             "selection for TARGET_RUN (default: the incumbent run)")
    target.add_argument("--memory", action="store_true",
                        help="Validate and print the semantic memory of the campaign; no model calls")
    target.add_argument("--memory-apply", metavar="PROPOSALS_JSON", type=Path,
                        help="Validate and apply a JSON list of add/revise/retire/skip proposals as the owner")
    target.add_argument("--init-campaign", metavar="NAME",
                        help="Create experiments/campaigns/NAME from a seed harness (see --from)")
    target.add_argument("--verify-runs", action="store_true",
                        help="Verify the evidence and saved scores of every run package of --campaign; no model calls")
    parser.add_argument("--from", dest="seed", metavar="SEED", default="default",
                        help="With --init-campaign: 'default' (the baseline in solver/), '<campaign>:<strategy>' "
                             "(e.g. campaign_v2:C4) or a folder with prompt.txt and task-instructions.txt")
    parser.add_argument("--solver-model", help="With --init-campaign: fixed model of the financial solver")
    parser.add_argument("--solver-effort", choices=("low", "medium", "high", "xhigh"),
                        help="With --init-campaign: fixed reasoning effort of the financial solver")
    parser.add_argument("--agent-model", help="With --init-campaign: fixed model of every optimizer agent")
    parser.add_argument("--agent-effort", choices=("low", "medium", "high", "xhigh"),
                        help="With --init-campaign: fixed reasoning effort of every optimizer agent")
    parser.add_argument("--description", default="", help="With --init-campaign: one-line campaign description")
    parser.add_argument("--evaluation-mode", choices=("full", "screening"), default="full",
                        help="With --init-campaign: default evaluation policy of the new campaign (default full: "
                             "every candidate on all Train questions, two full runs before promotion)")
    parser.add_argument("--past-campaigns", nargs="+", metavar="NAME", default=[],
                        help="With --init-campaign: earlier campaigns whose memory, experiment decisions and "
                             "strategies the planner and implementer may read (read-only)")
    parser.add_argument("--campaign", metavar="NAME",
                        help="The campaign of --history, --memory, --verify-runs and --resume SESSION_ID")
    parser.add_argument("--max-successes", type=int, default=3, help="With --history: successes per UID")
    parser.add_argument("--max-controls", type=int, default=2, help="With --history: failed controls per UID")
    parser.add_argument("--out", type=Path, help="With --history: write history.json, selection.json and "
                                                 "history.md to this folder instead of printing the overview")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Validate and plan without model calls (default)")
    action.add_argument("--execute", action="store_true", help="Make the planned analysis-agent calls")
    parser.add_argument("--security-probe", action="store_true",
                        help="With --execute: approve one live probe call if the model-free probe cannot run")
    args = parser.parse_args()
    if args.security_probe and not args.execute:
        parser.error("--security-probe requires --execute")
    if args.history is None and (args.out or args.max_successes != 3 or args.max_controls != 2):
        parser.error("--out, --max-successes and --max-controls require --history")
    if args.history is not None and (args.execute or args.check):
        parser.error("--history makes no model calls and takes no --check or --execute")
    if (args.memory or args.memory_apply) and (args.execute or args.check or args.security_probe):
        parser.error("--memory and --memory-apply make no model calls and take no --check or --execute")
    init_options = (args.solver_model, args.solver_effort, args.agent_model, args.agent_effort)
    if args.init_campaign and (args.execute or args.check or not all(init_options)):
        parser.error("--init-campaign needs --solver-model, --solver-effort, --agent-model and --agent-effort and "
                     "takes no --check or --execute")
    if not args.init_campaign and (any(init_options) or args.past_campaigns or args.seed != "default"):
        parser.error("--from, --solver-*, --agent-* and --past-campaigns require --init-campaign")
    if (args.history is not None or args.memory or args.memory_apply or args.verify_runs) and not args.campaign:
        parser.error("--history, --memory, --memory-apply and --verify-runs need --campaign")
    try:
        if args.init_campaign:
            init_campaign(args)
            return
        campaign = load_campaign(args.campaign)
        if args.verify_runs:
            verify_runs(campaign)
            return
        if args.history is not None:
            show_history(args.history or None, args.max_successes, args.max_controls, args.out, campaign)
            return
        if args.memory or args.memory_apply:
            memory_command(args.memory_apply, campaign)
            return
        if (args.plan and plan_mode(args.plan) in CAMPAIGN_MODES) or \
                (args.resume and is_campaign_reference(args.resume, campaign)):
            if args.security_probe:
                parser.error("--security-probe applies to analysis sessions only")
            campaign_main(args, campaign)
            return
        if args.resume and campaign and not Path(args.resume).is_absolute() and len(Path(args.resume).parts) == 1:
            args.resume = str(campaign.sessions_dir / args.resume)
        if args.plan and not args.execute:
            report, blocking = controller.check_plan(args.plan)
            print_check(report, blocking)
            raise SystemExit(1 if blocking else 0)
        if args.resume and not args.execute:
            session, ctx = controller.open_session(args.resume)
            print_resume_check(session, *controller.resume_check(session, ctx))
            return
        runtime = controller.discover_runtime()
        if args.plan:
            session, ctx = controller.create_session(args.plan)
            print(f"Created session {session.id}")
        else:
            session, ctx = controller.open_session(args.resume)
        state = controller.run_session(session, ctx, runtime, security_probe=args.security_probe)
        print_session(session, state)
        if state["status"] != "complete":
            print(f"Resume with: .\\.venv\\Scripts\\python.exe -B scripts/optimize.py --resume '{isolation.plain_path(session.dir)}' --execute")
            raise SystemExit(1)
    except PlanError as exc:
        parser.exit(2, f"Plan error: {exc}\n")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Optimizer error: {exc}\n")


if __name__ == "__main__":
    main()

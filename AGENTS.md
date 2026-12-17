# Instructions for coding assistants

This file is for coding assistants working on the repository. The lab's runtime agents (solver, analysts, planner, implementer) never read it: their instructions are passed explicitly and automatic instruction loading is switched off.

## Read first

[README](README.md), [SETUP](docs/SETUP.md), [WORKFLOW](docs/WORKFLOW.md), [ARCHITECTURE](docs/ARCHITECTURE.md) and [SCORING](docs/SCORING.md). Do not restate them here or in code comments; link to them.

## Paths and entry points

- Use repository-relative paths in code, docs and artifacts.
- Run Python as `.\.venv\Scripts\python.exe -B`.
- Use the entry points in `scripts/` (`optimize.py`, `solve.py`, `score.py`, `check_setup.py`, `smoke_test.py`), not ad hoc runners.

## Do not change without the user's explicit permission

- The dataset revision and its original fields. `score.py --verify-data` checks them.
- Scoring rules and the numerical-match semantics.
- Published strategies in `solver/` and the `campaign_v1` / `campaign_v2` records.
- Existing run packages, sessions and their integrity hashes.

## Keep the separations

- Reference answers, programs, evidence annotations and reviews are evaluator-side only. They never enter a solver input.
- The optimizer works on Train only. Validation is scored separately and stored outside the campaign folders.
- Do not weaken staging, the leak checks, the sandbox probe, the integrity checks or the Codex home checks.

## No live calls

- Do not run anything that calls a model or the solver. Leave every `--execute` to the user.
- Verify with `--check` and the offline tests instead.
- `solve.py` without `--execute` still creates a run package; remove packages and campaigns you create while testing.

## Tests

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests   # full
$env:FAHL_QUICK_TESTS = "1"                                    # skip the slow end-to-end tests
.\.venv\Scripts\python.exe -B -m unittest discover -s tests   # quick
Remove-Item Env:FAHL_QUICK_TESTS
```

`tests/test_example_plans.py` parses the example plans in `docs/examples/plans/`.

## Do not commit

- `.env`, `.env.optimizer` or any credentials
- the downloaded dataset in `data/`
- Codex homes or their contents
- campaign `runs/`, `sessions/` and `history/`
- `experiments/campaigns_validation/`

## When an interface changes

If a CLI flag, plan field or file layout changes, update the matching document and the example plans in the same change.

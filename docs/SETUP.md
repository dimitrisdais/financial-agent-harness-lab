# Setup

This guide installs the lab, downloads the dataset and checks that live runs can start. Offline checks run on any operating system. Live runs need native Windows.

Commands are PowerShell, run from the repository root.

## 1. Requirements

| Requirement | Needed for | Notes |
|---|---|---|
| Python 3.10 or later | Everything | A standard installation. The repository and the Codex homes must not sit inside the Python installation folder. Past runs used Python 3.14.7. |
| Native Windows | Live runs | The solver and the optimizer agents run in the Codex CLI's native Windows sandbox. |
| Codex CLI (`codex.exe`) | Live runs | Past runs used `codex-cli 0.172.0`. A newer version works if it supports the options the setup check tests. |
| Codex account with model access | Live runs | Campaigns accept `gpt-6-luna` and `gpt-6-sol`, with effort `low`, `medium`, `high` or `xhigh`. |

## 2. Install

```powershell
git clone https://github.com/dimitrisdais/financial-agent-harness-lab.git
cd financial-agent-harness-lab
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

The only third-party dependency is PyYAML.

## 3. Download the dataset

The lab uses the [MultiHiertt Reviewed Subset](https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset): 60 Train and 60 Validation questions. The dataset is public and needs no login. Place both files in `data/`:

```powershell
$base = "https://huggingface.co/datasets/dimitrisdais/multihiertt-reviewed-subset/resolve/main"
Invoke-WebRequest "$base/train.jsonl" -OutFile data\train.jsonl
Invoke-WebRequest "$base/validation.jsonl" -OutFile data\validation.jsonl
.\.venv\Scripts\python.exe -B scripts\score.py --verify-data
```

Expected output: `Verified reviewed-v1: 60 training and 60 validation records.` The check compares both files with fixed SHA-256 hashes. Any other version of the files is rejected. `data/` is Git-ignored.

## 4. Codex logins

The lab uses two dedicated Codex homes. Each holds its own login.

| Home | Default location | Used by |
|---|---|---|
| Solver | `~\.codex-financial-lab` | The financial solver, on Train and Validation |
| Optimizer | `~\.codex-financial-lab-optimizer` | The optimizer agents, on Train only |

They are separate on purpose. The solver home has processed Validation questions, so the optimizer refuses to use it. Neither may be your normal `~\.codex`. Neither may contain instructions in `AGENTS.md` or `AGENTS.override.md`, because those would reach every agent. The optimizer home must also be outside the repository.

Log in once to each:

```powershell
$env:CODEX_HOME = Join-Path $env:USERPROFILE '.codex-financial-lab'
New-Item -ItemType Directory -Force -Path $env:CODEX_HOME | Out-Null
codex login

$env:CODEX_HOME = Join-Path $env:USERPROFILE '.codex-financial-lab-optimizer'
New-Item -ItemType Directory -Force -Path $env:CODEX_HOME | Out-Null
codex login

Remove-Item Env:CODEX_HOME
```

The lab passes the right home to each process. You do not need to keep `CODEX_HOME` set.

## 5. Optional settings

The defaults work for most setups. Two Git-ignored files can override them. Environment variables take precedence over both. Relative paths resolve from the repository root.

**`.env`** (copy `.env.example`). Solver settings. Accepts only these keys:

| Key | Default | Purpose |
|---|---|---|
| `CODEX_BIN` | `codex.exe` on `PATH` | A specific native Codex executable |
| `CODEX_HOME` | `~\.codex-financial-lab` | Another solver home |
| `RUN_ARTIFACTS_DIR` | `workspaces` | Scratch folders for solver tasks |

**`.env.optimizer`** (copy `.env.optimizer.example`). Optimizer settings. Accepts only these keys:

| Key | Default | Purpose |
|---|---|---|
| `OPTIMIZER_STAGING_DIR` | `%LOCALAPPDATA%\financial-agent-harness-lab\optimizer\staging` | Temporary Train-only files the optimizer agents read. Must be outside the repository. Avoid OneDrive. |
| `OPTIMIZER_CODEX_HOME` | `~\.codex-financial-lab-optimizer` | Another optimizer home |

Optimizer sessions are always stored in their campaign folder, `experiments/campaigns/<campaign>/sessions/` (Git-ignored). There is no setting to move them.

## 6. Checks

Run them in this order. Only the last one calls a model.

| Command | What it checks | Model calls |
|---|---|---|
| `scripts\check_setup.py --offline` | Python version; the default baseline in `solver/`; the bundled reference campaigns; that `RUN_ARTIFACTS_DIR` is outside the published files | None |
| `scripts\score.py --verify-data` | Dataset hashes and record counts | None |
| `-m unittest discover -s tests` | The offline test suite. Set `$env:FAHL_QUICK_TESTS = "1"` to skip the slow end-to-end tests. | None |
| `scripts\check_setup.py` | Everything in `--offline`, plus: Codex is found and supports the required options; the solver login works; a sandbox probe confirms a task can read its own folder, cannot read a neighbouring folder and cannot write to its folder | None |
| `scripts\smoke_test.py --campaign <name> --execute` | Two Train questions solved live with the campaign's S1 strategy. Needs a campaign (see [WORKFLOW](WORKFLOW.md)). Without `--execute` it only prepares the tasks. | Two solver tasks |

Run each with `.\.venv\Scripts\python.exe -B`, for example:

```powershell
.\.venv\Scripts\python.exe -B scripts\check_setup.py --offline
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
.\.venv\Scripts\python.exe -B scripts\check_setup.py
```

The optimizer home is checked when a plan is checked: `scripts\optimize.py --plan <plan> --check`. [WORKFLOW](WORKFLOW.md) covers plans.

`check_setup.py` also prints the folder where withheld raw evidence would be written. That path is local to your machine.

## 7. Common problems

| Message (shortened) | Cause and fix |
|---|---|
| `Codex CLI executable was not found` | Install Codex and open a new PowerShell window, or set `CODEX_BIN`. |
| `Codex requires the native codex.exe` | A wrapper (for example an npm shim) was found. Use the native executable. |
| `Codex CLI lacks required flags` | The Codex version is too old or incompatible. Update it. |
| `Codex login status` failed | Log in with `CODEX_HOME` set to the solver home (section 4). |
| `Lab CODEX_HOME was not found` | Create the solver home and log in (section 4). |
| `... in CODEX_HOME contains instructions` | Empty or remove `AGENTS.md` / `AGENTS.override.md` in that home. |
| `Optimizer CODEX_HOME must differ from ...` | Use a separate optimizer home, not `~\.codex` or the solver home. |
| `Optimizer CODEX_HOME not found` | Create the optimizer home and log in (section 4). |
| `MXC probe did not verify ...` or the canary failed | The Windows sandbox is unavailable or blocked by a managed policy. Live runs cannot start on this machine. |
| `The Python runtime directory contains the repository or Codex home` | Use a standard Python installation in its own folder. |
| `OPTIMIZER_STAGING_DIR must be outside the repository` | Point it outside the repository. |
| `... set a shorter OPTIMIZER_STAGING_DIR` | The staging path is too long for Windows. Choose a shorter one. |
| `Staging directory is on a OneDrive-synced path` (warning) | Sync clients can lock files. Move staging outside OneDrive. |
| `Live execution requires native Windows MXC` | Live runs need Windows. Offline checks, tests and scoring still work. |
| `.env line N: expected one of ...` | An unsupported key. `.env` and `.env.optimizer` accept different keys (section 5). |
| Model or effort rejected by `--init-campaign` | Use an allowed model and effort (section 1). |

## Next

Continue with [WORKFLOW](WORKFLOW.md) to create a campaign and run the cycle.

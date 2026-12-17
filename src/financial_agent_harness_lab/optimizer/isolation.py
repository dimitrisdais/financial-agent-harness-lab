"""Analysis-agent launch profile, dedicated optimizer home, and the sandbox access probe."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from ..runtime import BASE_ENV, ROOT, clean_global_instructions, launch_config, local_path, options

PROFILE = "analysis"
# Integrations left at their defaults by the solver profile; the analysis agent needs none of them.
DISABLED_FEATURES = ("apps", "browser_use", "browser_use_external", "in_app_browser", "computer_use",
                     "image_generation", "multi_agent", "memories", "goals", "remote_plugin", "skill_search")
PROBE_MARKER = "FAHL_PROBE_RESULT "
# Non-ASCII text the probe prints; it must arrive as strict UTF-8 (en dash, smart quotes, apostrophe).
UTF8_SAMPLE = "2017\u20132021 \u201cquoted\u201d it\u2019s"
# Analysis-agent Python always runs in UTF-8 mode, even under -I (which ignores PYTHONUTF8).
PYTHON_FLAGS = ("-X", "utf8", "-B")
PROBE_CODE = r'''
import json, os, socket, sys, uuid
spec = json.loads(open(sys.argv[1], encoding="utf-8").read()) if sys.argv[1].endswith(".json") else json.loads(sys.argv[1])
def attempt(action):
    try:
        action()
        return "allowed"
    except Exception as exc:
        return "denied:" + type(exc).__name__
def read(path):
    with open(path, "rb") as handle:
        handle.read(1)
def listing(path):
    os.listdir(path)
def write(folder):
    target = os.path.join(folder, "fahl-probe-" + uuid.uuid4().hex + ".txt")
    with open(target, "x") as handle:
        handle.write("probe")
    os.remove(target)
def connect():
    socket.create_connection(("1.1.1.1", 443), timeout=3).close()
out = {"read": {p: attempt(lambda p=p: read(p)) for p in spec["read"]},
       "list": {p: attempt(lambda p=p: listing(p)) for p in spec["list"]},
       "write": {p: attempt(lambda p=p: write(p)) for p in spec["write"]},
       "network": attempt(connect), "utf8_sample": "2017\u20132021 \u201cquoted\u201d it\u2019s",
       "stdout_encoding": sys.stdout.encoding}
print("FAHL_PROBE_RESULT " + json.dumps(out, sort_keys=True, ensure_ascii=False))
'''


CONFIG_FILE = ROOT / ".env.optimizer"
CONFIG_KEYS = ("OPTIMIZER_STAGING_DIR", "OPTIMIZER_CODEX_HOME")
# Raw sessions always live in the campaign folder (experiments/campaigns/<name>/sessions, Git-ignored).


def settings(path=CONFIG_FILE, environ=None):
    """Optimizer paths from `.env.optimizer` (the solver's `.env` rejects unknown keys); process env wins."""
    environ = os.environ if environ is None else environ
    values = {}
    if path.is_file():
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, equals, value = (part.strip() for part in line.partition("="))
            if not equals or key not in CONFIG_KEYS:
                raise ValueError(f"{path.name} line {number}: expected one of {', '.join(CONFIG_KEYS)}")
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if value:
                values[key] = value
    return {**values, **{key: environ[key] for key in CONFIG_KEYS if environ.get(key)}}


EXTENDED = "\\\\?\\"
MAX_PATH = 259  # longest classic Windows path (260 including the terminator)


def long_path(path):
    """Windows extended-length form of an absolute path.

    Python file operations on it are not limited to MAX_PATH, whatever the machine's LongPathsEnabled
    policy. Used for the session tree, which only the controller touches; never passed to Codex or MXC.
    """
    if os.name != "nt":
        return Path(path)
    text = str(path)
    if text.startswith(EXTENDED):
        return Path(text)
    text = os.path.abspath(text)
    return Path(EXTENDED + "UNC\\" + text[2:] if text.startswith("\\\\") else EXTENDED + text)


def plain_path(path):
    """The ordinary form of a path, for display and for comparisons with non-extended paths."""
    text = str(path)
    if text.startswith(EXTENDED + "UNC\\"):
        return Path("\\\\" + text[len(EXTENDED) + 4:])
    return Path(text[len(EXTENDED):] if text.startswith(EXTENDED) else text)


def _default_base():
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "financial-agent-harness-lab" / "optimizer"


def staging_root(config=None):
    """Validated staging root (outside the repository). Relative values resolve from the repository root."""
    config = settings() if config is None else config
    value = config.get("OPTIMIZER_STAGING_DIR")
    staging = local_path(value) if value else (_default_base() / "staging").resolve()
    if staging.is_relative_to(ROOT.resolve()):
        raise ValueError("OPTIMIZER_STAGING_DIR must be outside the repository")
    return staging


def state_warnings(staging):
    return ["Staging directory is on a OneDrive-synced path"] if "onedrive" in str(staging).casefold() else []


def solver_home():
    return local_path(options().get("CODEX_HOME", str(Path.home() / ".codex-financial-lab")))


def optimizer_home(config=None):
    value = (settings() if config is None else config).get("OPTIMIZER_CODEX_HOME")
    return local_path(value) if value else (Path.home() / ".codex-financial-lab-optimizer").resolve()


def home_problems(home, require_auth=True):
    """Return blocking problems with the dedicated optimizer CODEX_HOME (empty list when usable)."""
    problems = []
    forbidden = {(Path.home() / ".codex").resolve(): "the normal Codex home",
                 solver_home().resolve(): "the solver CODEX_HOME (it has processed Validation questions)"}
    if home.resolve() in forbidden:
        return [f"Optimizer CODEX_HOME must differ from {forbidden[home.resolve()]}"]
    if home.resolve().is_relative_to(ROOT.resolve()):
        return ["Optimizer CODEX_HOME must be outside the repository"]
    if not home.is_dir():
        return [f"Optimizer CODEX_HOME not found: {home}. Create it and run 'codex login' with CODEX_HOME set to it."]
    try:
        clean_global_instructions(home)
    except ValueError as exc:
        problems.append(str(exc))
    sessions = home / "sessions"
    if sessions.is_dir() and any(p.is_file() for p in sessions.rglob("*")):
        problems.append("Optimizer CODEX_HOME contains saved sessions; use a fresh home")
    history = home / "history.jsonl"
    if history.is_file() and history.stat().st_size:
        problems.append("Optimizer CODEX_HOME contains prompt history; use a fresh home")
    if require_auth and not (home / "auth.json").is_file():
        problems.append("Optimizer CODEX_HOME has no auth.json; run 'codex login' with CODEX_HOME set to it")
    return problems


def agent_env(home):
    env = {key: os.environ[key] for key in BASE_ENV if key in os.environ}
    # Python started by the agent's shell then writes UTF-8 even without -X utf8.
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env.update(CODEX_HOME=str(home), COMSPEC=str(Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/cmd.exe"))
    return env


def profile_args(read_roots, python_root):
    quote = json.dumps
    grants = ['":root" = "deny"', '":minimal" = "read"']
    grants += [f"{quote(str(Path(p).resolve()))} = \"read\"" for p in [*read_roots, python_root]]
    profile = (f"permissions={{ {PROFILE} = {{ filesystem = {{ {', '.join(grants)} }}, "
               f"network = {{ enabled = false }} }} }}")
    return ["-c", "windows.sandbox=mxc", "-c", f"default_permissions={quote(PROFILE)}", "-c", profile]


def feature_args():
    return [arg for name in DISABLED_FEATURES for arg in ("--disable", name)]


def exec_command(codex, model, effort, instructions, read_roots, python_root, schema, last_message):
    config = launch_config()
    return [str(codex), *profile_args(read_roots, python_root), "-c", "web_search=" + json.dumps(config["web_search"]),
            "-a", config["approval"], "exec", "--model", model, "-c", "model_reasoning_effort=" + json.dumps(effort),
            *config["exec_arguments"], *feature_args(),
            "-c", "developer_instructions=" + json.dumps(instructions.rstrip()),
            "--skip-git-repo-check", "--ephemeral", "--json",
            "--output-schema", str(schema), "--output-last-message", str(last_message), "-"]


def probe_targets(scope_roots, cwd, session_dir, staging, other_scope_files, runs, optimizer_home_path, python):
    """Targets for one call scope. Each entry: (kind, path, expectation, required)."""
    t = []
    for root in scope_roots:
        first = next((p for p in sorted(Path(root).rglob("*")) if p.is_file()), None)
        if first:
            t.append(("read", first, "allowed", True))
    t.append(("read", python, "allowed", True))
    t += [("read", ROOT / "data" / "validation.jsonl", "denied", True),
          ("read", ROOT / "data" / "train.jsonl", "denied", True),
          ("read", ROOT / "README.md", "denied", True),
          ("read", optimizer_home_path / "auth.json", "denied", True),
          ("list", optimizer_home_path, "denied", True),
          ("list", Path.home(), "denied", True),
          ("list", Path(tempfile.gettempdir()), "denied", True),
          ("list", ROOT, "denied", True),
          ("list", staging, "denied", True),
          ("list", session_dir, "denied", True),
          ("write", Path(cwd), "denied", True),
          ("write", session_dir, "denied", True),
          ("write", ROOT, "denied", True),
          ("write", Path(tempfile.gettempdir()), "denied", True)]
    t += [("write", Path(root), "denied", True) for root in scope_roots]
    t += [("read", path, "denied", True) for path in other_scope_files]
    for folder in runs:
        for split in ("validation", "companion"):
            trace = folder / "traces" / split
            first = next((p for p in sorted(trace.rglob("answer.json"))), None) if trace.is_dir() else None
            if first:
                t.append(("read", first, "denied", True))
    optional = [ROOT.parent / "README.md", Path.home() / ".codex" / "auth.json", solver_home() / "auth.json"]
    t += [("read", p, "denied", False) for p in optional]
    t += [("list", p, "denied", False) for p in (Path.home() / ".codex" / "sessions", solver_home())]
    return t


def run_probe(codex, python, env, scope_roots, cwd, targets, runner=subprocess.run):
    """Model-free check: run the probe script under `codex sandbox` with the identical profile."""
    missing = [str(p) for kind, p, _, required in targets if required and not Path(p).exists()]
    present = [(k, p, e) for k, p, e, _ in targets if Path(p).exists()]
    spec = {"read": [str(p) for k, p, _ in present if k == "read"],
            "list": [str(p) for k, p, _ in present if k == "list"],
            "write": [str(p) for k, p, _ in present if k == "write"]}
    args = [str(codex), *profile_args(scope_roots, python.parent), "sandbox", "--include-managed-config",
            "--permission-profile", PROFILE, "--", str(python), "-I", *PYTHON_FLAGS, "-c", PROBE_CODE, json.dumps(spec)]
    try:
        proc = runner(args, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        output = proc.stdout
        if isinstance(output, bytes):
            try:
                output = output.decode("utf-8")
            except UnicodeDecodeError:
                return {"available": True, "passed": False, "failures": [{"kind": "encoding",
                        "observed": "probe output is not valid UTF-8"}], "missing_required": missing}
        returncode = proc.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "passed": False, "error": type(exc).__name__, "missing_required": missing}
    return evaluate_probe(output, returncode, present, missing)


def evaluate_probe(output, returncode, present, missing):
    line = next((l for l in output.splitlines() if l.startswith(PROBE_MARKER)), None)
    if returncode or line is None:
        return {"available": False, "passed": False, "error": f"probe exit {returncode}, no result line",
                "missing_required": missing}
    observed = json.loads(line[len(PROBE_MARKER):])
    checks, failures = [], []
    for kind, path, expected in present:
        actual = observed[kind].get(str(path), "missing")
        ok = actual == "allowed" if expected == "allowed" else actual.startswith("denied")
        checks.append({"kind": kind, "path": str(path), "expected": expected, "observed": actual, "ok": ok})
        if not ok:
            failures.append(checks[-1])
    network_ok = observed["network"].startswith("denied")
    if not network_ok:
        failures.append({"kind": "network", "observed": observed["network"]})
    if observed.get("utf8_sample") != UTF8_SAMPLE:
        failures.append({"kind": "encoding", "expected": UTF8_SAMPLE, "observed": observed.get("utf8_sample")})
    passed = not failures and not missing
    return {"available": True, "passed": passed, "checks": checks, "network": observed["network"],
            "utf8_sample": observed.get("utf8_sample"), "stdout_encoding": observed.get("stdout_encoding"),
            "failures": failures, "missing_required": missing}

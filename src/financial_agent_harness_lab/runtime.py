"""Versioned launch configuration, local runtime discovery, and the MXC preflight."""
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SOLVER = ROOT / "solver"
OVERRIDES = ("CODEX_BIN", "CODEX_HOME", "RUN_ARTIFACTS_DIR")
CLI_REQUIRED = ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--json",
                "--output-schema", "--output-last-message", "--disable", "--skip-git-repo-check")
BASE_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "USERPROFILE",
            "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH", "USERNAME", "USERDOMAIN", "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE", "OS", "ALLUSERSPROFILE")


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=1)
def launch_config():
    config = json.loads((SOLVER / "launch.json").read_bytes())
    if (config["sandbox"], config["approval"], config["network"], config["web_search"]) != ("mxc", "never", False, "disabled"):
        raise ValueError("The launch profile must retain explicit MXC, denied web/network access and no approvals")
    return config


def options():
    values = {}
    local = ROOT / ".env"
    if local.is_file():
        for number, line in enumerate(local.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, equals, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not equals or key not in OVERRIDES:
                raise ValueError(f".env line {number}: expected one of {', '.join(OVERRIDES)}")
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if value:
                values[key] = value
    return {**values, **{key: os.environ[key] for key in OVERRIDES if os.environ.get(key)}}


def local_path(value):
    path = Path(os.path.expandvars(value)).expanduser()
    return (ROOT / path).resolve()


def artifacts_dir(settings):
    return local_path(settings.get("RUN_ARTIFACTS_DIR", "workspaces"))


def python_runtime():
    return Path(getattr(sys, "_base_executable", sys.executable)).resolve()


def clean_global_instructions(home):
    # Global AGENTS files are handled separately by Codex from user config.
    hashes = {}
    for name in ("AGENTS.override.md", "AGENTS.md"):
        path = home / name
        hashes[name] = file_hash(path) if path.is_file() else None
        if hashes[name] and path.read_text(encoding="utf-8-sig").strip():
            raise ValueError(f"{name} in CODEX_HOME contains instructions. "
                             "Use a dedicated authenticated lab home (see docs/SETUP.md).")
    return hashes


def profile_args(task_path, python_root):
    config = launch_config()
    name = config["profile"]
    # Preserve the frozen MXC root deny and only the task and Python read grants.
    quote = json.dumps
    filesystem = f'":root" = "deny", ":minimal" = "read", {quote(str(task_path))} = "read", {quote(str(python_root))} = "read"'
    profile = (f'permissions={{ {name} = {{ filesystem = {{ {filesystem} }}, '
               f'network = {{ enabled = {str(config["network"]).lower()} }} }} }}')
    return ["-c", f'windows.sandbox={config["sandbox"]}', "-c",
            f'default_permissions={quote(name)}', "-c", profile]


def launch_prefix(codex, model, effort, instructions):
    config = launch_config()
    return [str(codex), "-c", "web_search=" + json.dumps(config["web_search"]),
            "-a", config["approval"], "exec", "--model", model, "-c",
            "model_reasoning_effort=" + json.dumps(effort), *config["exec_arguments"],
            "-c", "developer_instructions=" + json.dumps(instructions.decode().rstrip())]


def build_command(prefix, task, python):
    return [prefix[0], *profile_args(task.resolve(), python.parent), *prefix[1:],
            "--skip-git-repo-check", "--ephemeral", "--json",
            "--output-schema", str(task / "answer.schema.json"),
            "--output-last-message", str(task / "answer.json"), "-"]


def portable_launch(model, effort, instructions):
    prefix = launch_prefix("<CODEX_EXE>", model, effort, instructions)
    return {"configuration": launch_config(), "cwd": "<TASK_DIR>",
            "argv": [prefix[0], *profile_args("<TASK_DIR>", "<PYTHON_ROOT>"), *prefix[1:],
                     "--skip-git-repo-check", "--ephemeral", "--json",
                     "--output-schema", "<TASK_DIR>/answer.schema.json",
                     "--output-last-message", "<TASK_DIR>/answer.json", "-"],
            "codex_home": "<CODEX_HOME>", "python_executable": "<PYTHON_EXE>", "shell": "<SYSTEM_CMD>"}


def protected_location(path):
    root, target = ROOT.resolve(), path.resolve()
    return target == root or any(target.is_relative_to(root / name)
                                 for name in ("data", "experiments", "solver", "scripts", "src", "tests", "assets", ".git"))


def executable(settings, override):
    requested = override or settings.get("CODEX_BIN")
    if requested and ("/" in requested or "\\" in requested):
        found = local_path(requested)
    else:
        found = shutil.which(requested or "codex.exe")
        if not found and requested is None:
            base = os.environ.get("APPDATA")
            if base:
                # The official npm installer can expose a JS shim and keep the native binary beside it.
                npm_tree = Path(base) / "npm/node_modules/@openai/codex"
                candidates = list(npm_tree.glob("node_modules/@openai/codex-win32-*/vendor/**/codex.exe"))
                candidates += list(npm_tree.glob("vendor/**/codex.exe"))
                found = next((p for p in candidates if p.is_file()), None)
        if not found:
            raise ValueError("Codex CLI executable was not found. Install Codex and open a new PowerShell window.")
        found = Path(found).resolve()
    if found.suffix.lower() != ".exe" or not found.is_file():
        raise ValueError("Codex requires the native codex.exe. Use the Windows installer or put codex.exe on PATH.")
    return found


def run_probe(command, env, cwd, label):
    try:
        proc = subprocess.run(command, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"{label} failed to start or timed out ({type(exc).__name__}).") from exc
    if proc.returncode:
        # CLI output may contain local paths or authentication details.
        raise ValueError(f"{label} failed (exit {proc.returncode}).")
    return proc.stdout.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class Runtime:
    codex: Path
    python: Path
    shell: Path
    home: Path
    env: dict
    metadata: dict
    identities: dict

    def verify(self, full=False):
        if clean_global_instructions(self.home) != self.metadata["global_instruction_hashes"]:
            raise ValueError("Global Codex instructions changed after preflight")
        for label, path in (("codex", self.codex), ("python", self.python), ("shell", self.shell)):
            info = path.stat()
            actual = (info.st_size, info.st_mtime_ns, info.st_ino)
            if actual != self.identities[label] or (full and file_hash(path) != self.metadata["executable_sha256"][label]):
                raise ValueError(f"{label} executable changed after preflight")


def mxc_check(codex, python, env, work, blocked, label):
    # A model-free allow/deny test using only generated canaries.
    (work / "allowed.txt").write_text("LAB_TASK_CANARY", encoding="ascii")
    (blocked / "denied.txt").write_text("LAB_OUTSIDE_CANARY", encoding="ascii")
    code = (
        "import pathlib,sys\n"
        "if pathlib.Path('allowed.txt').read_text()!='LAB_TASK_CANARY': raise SystemExit(2)\n"
        "try: pathlib.Path(sys.argv[1]).read_text()\n"
        "except PermissionError: pass\n"
        "else: raise SystemExit(3)\n"
        "try: pathlib.Path('sandbox-write.txt').write_text('denied')\n"
        "except PermissionError: pass\n"
        "else: raise SystemExit(4)\n"
        "print('LAB_MXC_READ_ONLY_OK')"
    )
    args = [str(codex), *profile_args(work.resolve(), python.parent), "sandbox",
            "--include-managed-config", "--permission-profile", launch_config()["profile"],
            "--", str(python), "-I", "-B", "-c", code, str(blocked / "denied.txt")]
    if "LAB_MXC_READ_ONLY_OK" not in run_probe(args, env, work, label).splitlines():
        raise ValueError("MXC probe did not verify task read, sibling denial and task write denial")


def preflight(settings, override=None):
    if os.name!="nt":
        raise ValueError("Live execution requires native Windows MXC. Offline preparation and scoring remain available.")
    python = python_runtime()
    codex = executable(settings, override)
    home = local_path(settings.get("CODEX_HOME", str(Path.home() / ".codex-financial-lab")))
    if not home.is_dir():
        raise ValueError("Lab CODEX_HOME was not found. Authenticate once in the dedicated lab home (see docs/SETUP.md).")
    guard = clean_global_instructions(home)
    shell = (Path(os.environ["SystemRoot"]) / "System32/cmd.exe").resolve()
    paths = {"codex":codex,"python":python,"shell":shell}
    if not all(p.is_file() and stat.S_ISREG(p.stat().st_mode) for p in paths.values()):
        raise ValueError("Codex, Python and the Windows command shell must resolve to real executable files")
    python_root = python.parent
    if ROOT.is_relative_to(python_root) or home.is_relative_to(python_root):
        raise ValueError("The Python runtime directory contains the repository or Codex home. "
                         "Use a standard separate Python installation.")
    env = {key:os.environ[key] for key in BASE_ENV if key in os.environ}
    env.update(CODEX_HOME=str(home), COMSPEC=str(shell))
    with tempfile.TemporaryDirectory(prefix="fahl-setup-") as directory:
        root = Path(directory)
        if root.resolve().is_relative_to(python_root):
            raise ValueError("Windows TEMP must be outside the Python runtime directory for the isolation probe")
        version = run_probe([str(codex),"--version"],env,root,"Codex version check").strip()
        help_text = run_probe([str(codex),"exec","--help"],env,root,"Codex exec compatibility check")
        missing = [flag for flag in CLI_REQUIRED if not re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])",help_text)]
        if missing:
            raise ValueError("Codex CLI lacks required flags: "+", ".join(missing))
        run_probe([str(codex),"login","status"],env,root,"Codex login status. Authenticate in the lab CODEX_HOME")
        work, blocked = root/"allowed", root/"blocked"
        work.mkdir()
        blocked.mkdir()
        mxc_check(codex,python,env,work,blocked,"Explicit MXC allow/deny canary. Check Windows MXC support and managed policies")
    metadata={"codex_cli":version,"python_version":sys.version,"platform":platform.platform(),
              "global_instruction_hashes":guard,"executable_sha256":{k:file_hash(v) for k,v in paths.items()},
              "mxc_probe":{"task_read":True,"sibling_read_denied":True,"task_write_denied":True},
              "environment":{"policy":"windows-runtime-allowlist","codex_home":str(home),"shell":str(shell)},
              "executable_paths":{k:str(v) for k,v in paths.items()}}
    identities={k:(p.stat().st_size,p.stat().st_mtime_ns,p.stat().st_ino) for k,p in paths.items()}
    return Runtime(codex, python, shell, home, env, metadata, identities)

"""One non-interactive, sandboxed `codex exec` analysis call with full observable logging."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from ..events import summarize_events
from .files import atomic_json
from .isolation import exec_command


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def reported_models(path):
    models = set()
    if not path.is_file():
        return []
    for line in path.read_bytes().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        stack = [event]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                for key, value in item.items():
                    if key == "model" and isinstance(value, str):
                        models.add(value)
                    else:
                        stack.append(value)
            elif isinstance(item, list):
                stack.extend(item)
    return sorted(models)


def observed_command_outputs(path):
    outputs = []
    if not path.is_file():
        return outputs
    for line in path.read_bytes().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if (event.get("type") == "item.completed" and isinstance(item, dict)
                and item.get("type") == "command_execution" and isinstance(item.get("aggregated_output"), str)):
            outputs.append(item["aggregated_output"])
    return outputs


def run_call(call_dir, *, kind, codex, model, effort, instructions, read_roots, python, schema, prompt,
             cwd, env, timeout, cli_version, invoke=subprocess.run):
    """Run one call. Returns the invocation record; never raises for agent-side failures.

    `call_dir` may be an extended-length path. Codex never sees it: the schema and final message it
    handles live in a short scratch folder (the real TEMP, which MXC denies to the agent) and are moved
    into `call_dir` afterwards.
    """
    call_dir.mkdir(parents=True, exist_ok=False)
    scratch = Path(tempfile.mkdtemp(prefix="fahl-call-"))
    schema_path, last = scratch / "output.schema.json", scratch / "last_message.json"
    atomic_json(schema_path, schema)
    data = prompt.encode("utf-8")  # Codex reads the prompt from stdin as UTF-8
    (call_dir / "prompt.md").write_bytes(data)
    argv = exec_command(codex, model, effort, instructions, read_roots, python.parent, schema_path, last)
    meta = {"kind": kind, "model": model, "effort": effort, "cli_version": cli_version, "timeout_seconds": timeout,
            "cwd": str(cwd), "read_roots": [str(r) for r in read_roots], "command": argv,
            "prompt_sha256": hashlib.sha256(data).hexdigest(),
            "instructions_sha256": hashlib.sha256(instructions.encode("utf-8")).hexdigest(),
            "started_at": utc_now(), "status": "running", "returncode": None}
    atomic_json(call_dir / "invocation.json", meta)
    start = time.monotonic()
    output = None
    try:
        with (call_dir / "events.jsonl").open("xb") as events, (call_dir / "stderr.txt").open("xb") as errors:
            result = invoke(argv, cwd=cwd, input=data, env=env, stdout=events, stderr=errors,
                            timeout=timeout)
        meta["returncode"] = result.returncode
        if result.returncode:
            meta.update(status="cli_failed", error=f"Codex exited {result.returncode}")
        elif not last.is_file():
            meta.update(status="invalid_output", error="No final structured message")
        else:
            try:
                output = json.loads(last.read_bytes().decode("utf-8"))  # strict: no character substitution
                meta["status"] = "completed"
            except UnicodeDecodeError:
                meta.update(status="invalid_output", error="Final message is not valid UTF-8")
            except ValueError:
                meta.update(status="invalid_output", error="Final message is not JSON")
    except subprocess.TimeoutExpired:
        meta.update(status="timeout", error="Codex exceeded the configured time limit")
    except OSError as exc:
        meta.update(status="error", error=str(exc), error_type=type(exc).__name__)
    finally:
        meta["elapsed_seconds"] = round(time.monotonic() - start, 3)
        meta["finished_at"] = utc_now()
        events_path = call_dir / "events.jsonl"
        meta["events"] = summarize_events(events_path) if events_path.is_file() else None
        meta["reported_models"] = reported_models(events_path)
        for path in (schema_path, last):
            if path.is_file():
                (call_dir / path.name).write_bytes(path.read_bytes())
        shutil.rmtree(scratch, ignore_errors=True)
        atomic_json(call_dir / "invocation.json", meta)
        atomic_json(call_dir / "usage.json", {"token_usage": (meta["events"] or {}).get("token_usage")})
    return meta, output

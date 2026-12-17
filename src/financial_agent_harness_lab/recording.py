"""Capture from Codex in private scratch and project one immutable portable attempt."""
from datetime import datetime, timezone
import hashlib
import json
import re
import subprocess
import time

from .evidence import PRIVATE_TEXT
from .events import summarize_events
from .run_format import OK, exact, trace_name, write_attempt
from .runtime import build_command, launch_prefix
from .storage import atomic_json


def project_file(path, aliases):
    raw=path.read_bytes()
    try:
        text=raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None,{"original_sha256":hashlib.sha256(raw).hexdigest(),
                     "substitutions":{},"status":"withheld","categories":["non_utf8_bytes"]}
    matches={}
    pairs={}
    for value,placeholder in aliases.items():
        if value:
            for spell in (value,value.replace("\\","\\\\"),value.replace("\\","\\\\\\\\"),
                          value.replace("\\","/")):
                pairs[spell.casefold()]=placeholder
    if pairs:
        pattern=re.compile("|".join(map(re.escape,sorted(pairs,key=len,reverse=True))),re.I)

        def substitute(match):
            placeholder=pairs[match[0].casefold()]
            matches[placeholder]=matches.get(placeholder,0)+1
            return placeholder

        text=pattern.sub(substitute,text)
    if PRIVATE_TEXT.search(text):
        # Retain this original in private scratch rather than expose unrecognized personal strings.
        return None,{"original_sha256":hashlib.sha256(raw).hexdigest(),
                     "substitutions":matches,"status":"withheld","categories":["sensitive_text"]}
    if not matches:
        return raw,exact(raw)
    projected=text.encode()
    return projected,{"original_sha256":hashlib.sha256(raw).hexdigest(),
                      "sha256":hashlib.sha256(projected).hexdigest(),"status":"sanitized","substitutions":matches}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def capture(scratch, task, staged, config, prompt, instructions, launch, runtime):
    """The actual process receives only the short-lived task directory and frozen stdin."""
    launched=build_command(launch_prefix(runtime.codex,config["model"],config["reasoning_effort"],instructions),task,runtime.python)
    meta={"uid":staged["uid"],"split":staged["split"],"model":config["model"],"effort":config["reasoning_effort"],
          "command":launched,"cwd":str(task),"timeout_seconds":launch["timeout_seconds"],
          "runtime":runtime.metadata,"started_at":utc_now(),"status":"running","returncode":None,
          "prompt_sha256":hashlib.sha256(prompt).hexdigest()}
    atomic_json(scratch/"invocation.json",meta)
    start=time.monotonic()
    try:
        with (scratch/"codex_events.jsonl").open("xb") as events,(scratch/"stderr.txt").open("xb") as stderr:
            runtime.verify()
            result=subprocess.run(launched,cwd=task,input=prompt,env=runtime.env,
                                  stdout=events,stderr=stderr,timeout=launch["timeout_seconds"])
        meta["returncode"]=result.returncode
        if result.returncode:
            meta.update(status="cli_failed",error=f"Codex exited {result.returncode}")
        else:
            answer=json.loads((task/"answer.json").read_bytes())
            if not isinstance(answer,dict) or set(answer)!={"answer","brief_work"} or any(
                    not isinstance(value,str) for value in answer.values()):
                raise ValueError("Malformed structured response")
            meta["status"]="unresolved" if answer["answer"].strip().upper()=="UNRESOLVED" else "ok"
    except subprocess.TimeoutExpired:
        meta.update(status="timeout",error="Codex exceeded the configured time limit")
    except KeyboardInterrupt:
        meta.update(status="interrupted",error="Execution interrupted")
        raise
    except (OSError,ValueError) as exc:
        meta.update(status="error",error=str(exc),error_type=type(exc).__name__)
    finally:
        meta["elapsed_seconds"]=round(time.monotonic()-start,3)
        meta["finished_at"]=utc_now()
        atomic_json(scratch/"invocation.json",meta)


def publish_attempt(folder,scratch,record):
    frozen=json.loads((scratch/"plan.json").read_bytes())
    # If the runner stopped before the subprocess returned, retain its partial evidence.
    invocation=scratch/"invocation.json"
    if invocation.is_file():
        observed=json.loads(invocation.read_bytes())
    else:
        observed={**frozen["settings"],"uid":record["uid"],"split":record["split"],"status":"interrupted"}
        atomic_json(invocation,observed)
    output=trace_name(record["split"],record["uid"],frozen["attempt_id"])
    names={key:scratch/"task"/key for key in ("task.json","AGENTS.md","answer.schema.json","answer.json")}
    names.update({key:scratch/key for key in ("codex_events.jsonl","stderr.txt","invocation.json")})
    artifacts={}
    files={}
    retain_private=False
    for name,path in names.items():
        if not path.is_file():
            continue
        data,info=project_file(path,frozen["aliases"])
        if name=="answer.json" and data is None and observed["status"] in OK:
            answer=json.loads(path.read_bytes())
            if not PRIVATE_TEXT.search(answer["answer"]):
                work,count=PRIVATE_TEXT.subn("<REDACTED>",answer["brief_work"])
                candidate=(json.dumps({**answer,"brief_work":work},ensure_ascii=False)+"\n").encode()
                if count and not PRIVATE_TEXT.search(candidate.decode()):
                    data=candidate
                    info={"original_sha256":info["original_sha256"],"sha256":hashlib.sha256(data).hexdigest(),
                          "substitutions":{"<REDACTED>":count},"status":"sanitized"}
                    retain_private=True
        artifacts[name]=info
        if data is not None:
            files[name]=data
    events=summarize_events(names["codex_events.jsonl"]) if names["codex_events.jsonl"].is_file() else None
    status=observed["status"] if observed["status"]!="running" else "interrupted"
    if status in OK and "answer.json" not in files:
        status="error"
    receipt={"path":output,"split":record["split"],"uid":record["uid"],"attempt_id":frozen["attempt_id"],
             "status":status,"companion":False,"source":None,"snapshot":frozen["snapshot"],
             "artifacts":artifacts,"absent":{name:"not emitted before process ended" for name in names.keys()-artifacts.keys()},
             "events":events,"effective_prompt_sha256":observed.get("prompt_sha256"),
             "runtime_fingerprint":frozen["runtime_fingerprint"]}
    write_attempt(folder,receipt,files)
    return retain_private or any(item["status"]=="withheld" for item in artifacts.values())

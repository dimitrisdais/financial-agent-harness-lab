"""Canonical run lifecycle and shared evaluator-side artifact contract."""
from collections import Counter
import json
import re

from .evidence import PRIVATE_TEXT, package_path, verify_hash
from .events import summarize_events
from .storage import atomic_bytes, atomic_json
from score import INPUTS, MODES, ROOT, SPLITS, digest, evaluate_selection, read

FORMAT = "run-v1"
RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
UID = re.compile(r"[a-f0-9]{32}")
OK = {"ok", "unresolved"}
FAILURE = {"error", "cli_failed", "timeout", "interrupted", "incomplete_evidence", "codex-failed"}
TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
CONFIG_KEYS = {"run_id", "name", "harness", "model", "reasoning_effort", "dataset"}
SNAPSHOT_FILES = {"prompt.txt", "task-instructions.txt", "answer.schema.json", "launch.template.json"}
TASK_FILES = {"task.json", "AGENTS.md", "answer.schema.json", "invocation.json", "stderr.txt", "codex_events.jsonl"}
PAYLOAD_FIELDS = ("uid","question","paragraphs","tables")


def prepare_inputs(record):
    return {"uid":record["uid"],"question":record["qa"]["question"],
            "paragraphs":record["paragraphs"],"tables":record["tables"]}


def exact(data):
    sha = digest(data)
    return {"original_sha256":sha, "sha256":sha, "status":"exact", "substitutions":{}}


def fingerprint(checksums):
    return digest(json.dumps(checksums,sort_keys=True,separators=(",",":")).encode())


def write_snapshot(folder, files):
    if not SNAPSHOT_FILES <= files.keys():
        raise ValueError("Incomplete solver snapshot")
    checksums = {name:digest(data) for name,data in sorted(files.items())}
    snapshot = fingerprint(checksums)[:16]
    target = folder / "solver" / "snapshots" / snapshot
    for name,data in files.items():
        path = package_path(target,name)
        if path.exists() and path.read_bytes()!=data:
            raise ValueError(f"Snapshot collision at {path}")
        path.parent.mkdir(parents=True,exist_ok=True)
        if not path.exists():
            atomic_bytes(path,data)
    return snapshot, checksums


def write_header(folder, config, manifest, template, snapshots, *, payloads, default_snapshot=None, sources=None):
    if config["run_id"]!=folder.name or not RUN_ID.fullmatch(folder.name):
        raise ValueError("Invalid run ID")
    for filename,value in (("config.json",config),("manifest.json",manifest),("launch.template.json",template)):
        atomic_json(folder/filename, value)
    freeze = {name:digest((folder/name).read_bytes())
              for name in ("config.json","manifest.json","launch.template.json")}
    seed = {"format":FORMAT,"run_id":folder.name,"frozen":freeze,"snapshots":snapshots,
            "payload_sha256":payloads,"default_snapshot":default_snapshot,"sources":sources or {}}
    atomic_json(folder/"evidence.json", seed)
    return seed


def trace_name(split,uid,attempt):
    if split not in (*SPLITS,"companion") or not UID.fullmatch(uid) or not re.fullmatch(r"[a-z0-9-]+",attempt):
        raise ValueError("Invalid trace identifier")
    return f"traces/{split}/{uid}/{attempt}"


def write_attempt(folder, record, files):
    # The receipt is written last. An interrupted write leaves no selected attempt.
    base = package_path(folder,record["path"])
    base.mkdir(parents=True,exist_ok=True)
    receipt = base/"evidence.json"
    if receipt.is_file():
        if read(receipt)!=record:
            raise ValueError(f"Attempt already frozen: {record['path']}")
        return
    for name,data in files.items():
        atomic_bytes(package_path(base,name),data)
    atomic_json(receipt,record)


def check_run_header(folder, catalog, dataset):
    config = read(folder/"config.json")
    manifest = read(folder/"manifest.json")
    if (catalog["format"]!=FORMAT or catalog["run_id"]!=folder.name or config["run_id"]!=folder.name
            or set(config)!=CONFIG_KEYS or not RUN_ID.fullmatch(folder.name) or config["dataset"]!="reviewed-v1"):
        raise ValueError(f"{folder.name}: invalid canonical run header")
    registry=read(ROOT/"solver/harnesses.json")["harnesses"]
    registered=registry.get(config["harness"])
    if (not registered or registered["name"]!=config["name"] or not config["model"]
            or config["reasoning_effort"] not in {"low","medium","high","xhigh"}):
        raise ValueError(f"{folder.name}: invalid solver settings")
    frozen = {"config.json","manifest.json","launch.template.json"}
    if set(catalog["frozen"])!=frozen or any(
            digest((folder/name).read_bytes())!=expected for name,expected in catalog["frozen"].items()):
        raise ValueError(f"{folder.name}: immutable run configuration changed")
    plan = (folder/"launch.template.json").read_text(encoding="utf-8")
    if PRIVATE_TEXT.search(plan) or json.loads(plan)["cwd"]!="<TASK_DIR>":
        raise ValueError(f"{folder.name}: invalid portable launch metadata")
    if manifest["dataset_sha256"]!=INPUTS:
        raise ValueError(f"{folder.name}: dataset hashes changed")
    keys = [(row["split"],row["uid"]) for row in manifest["selection"]]
    if not keys or len(keys)!=len(set(keys)) or not set(keys)<=dataset.keys():
        raise ValueError(f"{folder.name}: invalid frozen selection")
    if set(catalog["payload_sha256"])!={uid for _,uid in keys}:
        raise ValueError(f"{folder.name}: missing frozen task fingerprints")
    if catalog["default_snapshot"] is not None and catalog["default_snapshot"] not in catalog["snapshots"]:
        raise ValueError(f"{folder.name}: missing default snapshot")
    return config,manifest


def read_attempts(folder):
    return [read(path) for path in sorted((folder/"traces").glob("*/*/*/evidence.json"))]


def derive(folder, config, manifest, attempts, dataset):
    table = {}
    attempted = set()
    retry = {}
    by_key = {(row["split"],row["uid"]):row for row in manifest["selection"]}
    for attempt in attempts:
        key = (attempt["split"],attempt["uid"])
        if attempt["companion"]:
            if key in by_key or attempt["status"] not in OK:
                raise ValueError(f"{attempt['path']}: invalid companion")
            continue
        if key not in by_key:
            raise ValueError(f"{attempt['path']}: attempt outside the frozen selection")
        attempted.add(key)
        if attempt["status"] in OK:
            if key in table:
                raise ValueError(f"{attempt['path']}: duplicate successful attempt")
            table[key] = attempt
        elif attempt["status"] not in FAILURE:
            raise ValueError(f"{attempt['path']}: invalid recorded status")

    counts = Counter({"selected":len(table),"companion":0,"retryable_failure":0})
    for item in attempts:
        key = (item["split"],item["uid"])
        if item["companion"]:
            counts["companion"]+=1
        elif item["status"] not in OK:
            counts["retryable_failure"]+=1
            if key in table:
                retry[item["path"]] = table[key]["path"]

    predictions = []
    totals = {split:Counter() for split in SPLITS}
    attributed = Counter()
    for key,selected in by_key.items():
        if key not in table:
            continue
        attempt = table[key]
        split,uid = key
        answer = read(package_path(folder,f'{attempt["path"]}/answer.json'))
        if (set(answer)!={"answer","brief_work"} or any(not isinstance(value,str) for value in answer.values())
                or (answer["answer"].strip().upper()=="UNRESOLVED") != (attempt["status"]=="unresolved")):
            raise ValueError(f"{attempt['path']}: invalid structured answer or status")
        prediction = {"uid":uid,"split":split,"status":attempt["status"],**answer,"workspace":attempt["path"],
                      **attempt.get("adjudication",{})}
        if "batch" in selected:
            prediction["batch"]=selected["batch"]
        predictions.append(prediction)
        events = attempt.get("events") or {}
        usage = events.get("token_usage")
        if usage:
            attributed[split]+=1
            totals[split].update(usage)

    complete = len(table)==len(by_key)
    state = "complete" if complete else "prepared" if not attempted else "failed" if len(attempted)==len(by_key) else "partial"
    expected = Counter(split for split,_ in by_key)
    usage = {split:{"attributed_questions":attributed[split],"expected_questions":expected[split],
                    "totals":{key:totals[split][key] for key in TOKEN_KEYS} if attributed[split] else None}
             for split in SPLITS}
    scores = None
    if complete:
        scores,details = evaluate_selection(folder.name,manifest,predictions,dataset)
        for row,decision in zip(predictions,details):
            row.update({mode+"_correct":decision[mode]["correct"] for mode in MODES})
    return predictions,scores,usage,state,dict(counts),retry


def finalize(folder,dataset):
    catalog=read(folder/"evidence.json")
    config,manifest=check_run_header(folder,catalog,dataset)
    attempts=read_attempts(folder)
    results,scores,usage,state,counts,retry=derive(folder,config,manifest,attempts,dataset)
    atomic_bytes(folder/"results.jsonl",b"".join((json.dumps(x,ensure_ascii=False,separators=(",",":"))+"\n").encode() for x in results))
    if scores is not None:
        atomic_json(folder/"scores.json",scores)
    atomic_json(folder/"token_usage.json",usage)
    catalog.update(state=state,coverage=counts,retry_links=retry,
                   attempts=[{"path":item["path"],"sha256":digest((folder/item["path"]/"evidence.json").read_bytes())}
                             for item in attempts])
    atomic_json(folder/"evidence.json",catalog)
    return state


def load_run(folder,dataset,*,verify_files=True):
    catalog=read(folder/"evidence.json")
    config,manifest=check_run_header(folder,catalog,dataset)
    if verify_files:
        for item in manifest["selection"]:
            uid=item["uid"]
            payload=json.dumps(prepare_inputs(dataset[item["split"],uid]),ensure_ascii=False,indent=2).encode()
            if digest(payload)!=catalog["payload_sha256"][uid]:
                raise ValueError(f"{uid}: payload differs from frozen dataset")
        for snapshot,items in catalog["snapshots"].items():
            if snapshot!=fingerprint(items)[:16] or not SNAPSHOT_FILES <= items.keys():
                raise ValueError(f"{folder.name}: invalid snapshot identifier")
            for name,checksum in items.items():
                path=package_path(folder,f"solver/snapshots/{snapshot}/{name}")
                content=path.read_bytes()
                if digest(content)!=checksum or PRIVATE_TEXT.search(content.decode("utf-8-sig")):
                    raise ValueError(f"{path.name}: invalid snapshot hash or sensitive content")
        for source in catalog["sources"].values():
            for artifact in source["artifacts"].values():
                verify_hash(folder,artifact["path"],artifact)
    attempts=read_attempts(folder)
    if [r["path"] for r in attempts]!=[r["path"] for r in catalog["attempts"]]:
        raise ValueError(f"{folder.name}: attempt inventory mismatch")
    withheld=0
    for attempt,entry in zip(attempts,catalog["attempts"]):
        expected=trace_name(attempt["split"],attempt["uid"],attempt["attempt_id"])
        if (attempt["path"]!=expected or attempt["snapshot"] not in catalog["snapshots"]
                or attempt.get("source") not in {None,*catalog["sources"]}
                or digest((folder/expected/"evidence.json").read_bytes())!=entry["sha256"]):
            raise ValueError(f"{expected}: invalid attempt linkage or checksum")
        if not verify_files:
            continue
        artifacts=attempt["artifacts"]
        withheld+=sum(a["status"]=="withheld" for a in artifacts.values())
        if not TASK_FILES <= artifacts.keys()|set(attempt.get("absent",{})):
            raise ValueError(f"{expected}: missing artifact coverage")
        paths={name:verify_hash(folder,f"{expected}/{name}",value) for name,value in artifacts.items()}
        if set(attempt.get("absent",{}))&paths.keys():
            raise ValueError(f"{expected}: contradictory artifact absence")
        if paths.get("task.json"):
            task=read(paths["task.json"])
            if set(task)!={"uid","question","paragraphs","tables"} or task["uid"]!=attempt["uid"]:
                raise ValueError(f"{expected}: task payload is invalid")
            if not attempt["companion"] and artifacts["task.json"]["original_sha256"]!=catalog["payload_sha256"][attempt["uid"]]:
                raise ValueError(f"{expected}: original task checksum differs from frozen payload")
        if paths.get("invocation.json"):
            invocation=read(paths["invocation.json"])
            if (invocation["uid"],invocation["model"],invocation["effort"])!=(attempt["uid"],config["model"],config["reasoning_effort"]):
                raise ValueError(f"{expected}: invocation settings differ")
            if attempt.get("effective_prompt_sha256") and invocation.get("prompt_sha256",invocation.get("sha256",{}).get("prompt"))!=attempt["effective_prompt_sha256"]:
                raise ValueError(f"{expected}: effective prompt checksum differs")
            if attempt.get("source"):
                source=catalog["sources"][attempt["source"]]["artifacts"]
                if invocation.get("solver_bundle_sha256")!=source["bundle.json"]["original_sha256"]:
                    raise ValueError(f"{expected}: historical bundle linkage differs")
                material=catalog["snapshots"][attempt["snapshot"]]
                prompt=next((source[key] for key in ("final-prompt.txt","prompt.txt") if key in source
                             and source[key]["original_sha256"]==invocation["prompt_sha256"]),None)
                if (prompt is None or material["prompt.txt"]!=prompt["sha256"]
                        or material["task-instructions.txt"]!=source["task-AGENTS.md"]["sha256"]
                        or material["answer.schema.json"]!=source["answer.schema.json"]["sha256"]):
                    raise ValueError(f"{expected}: historical snapshot linkage differs")
            if paths.get("answer.schema.json") and digest(paths["answer.schema.json"].read_bytes())!=catalog["snapshots"][attempt["snapshot"]]["answer.schema.json"]:
                raise ValueError(f"{expected}: task schema differs from snapshot")
        if paths.get("codex_events.jsonl"):
            observed=summarize_events(paths["codex_events.jsonl"])
            expected_events=attempt.get("events")
            if expected_events is None or any(observed[key]!=value for key,value in expected_events.items()):
                raise ValueError(f"{expected}: event summary differs")
    results,scores,usage,state,counts,retry=derive(folder,config,manifest,attempts,dataset)
    saved=[json.loads(line) for line in (folder/"results.jsonl").read_bytes().splitlines()]
    saved_scores=read(folder/"scores.json") if (folder/"scores.json").is_file() else None
    if (saved,saved_scores,read(folder/"token_usage.json"),catalog["state"],catalog["coverage"],catalog["retry_links"])!=(
            results,scores,usage,state,counts,retry):
        raise ValueError(f"{folder.name}: derived results, scores, usage or state differs")
    return {"config":config,"manifest":manifest,"evidence":catalog,"attempts":attempts,"scores":scores,
            "state":state,"counts":counts,"withheld":withheld}


def verify_package(folder,dataset=None):
    if dataset is None:
        from score import load_dataset
        dataset=load_dataset()
    live=load_run(folder,dataset)
    return Counter(live["counts"]),live["withheld"]

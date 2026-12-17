"""Execute prepared run packages with the frozen solver runner (used by scripts/solve.py and the campaign
controller; packages are prepared by financial_agent_harness_lab.optimizer.evaluation.prepare_run)."""
from pathlib import Path
import json
import os
import sys
import shutil
import tempfile
from contextlib import contextmanager

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from financial_agent_harness_lab.runtime import artifacts_dir, file_hash, options, portable_launch
from financial_agent_harness_lab.recording import capture, publish_attempt
from financial_agent_harness_lab.evidence import package_path
from financial_agent_harness_lab.run_format import OK, check_run_header, finalize, fingerprint, load_run, prepare_inputs
from financial_agent_harness_lab.storage import atomic_bytes, atomic_json
from score import ROOT, digest, read


def setup_task(task, record, schema, instructions):
    task.mkdir(exist_ok=True)
    content = json.dumps(prepare_inputs(record), ensure_ascii=False, indent=2).encode()
    atomic_bytes(task/"task.json",content)
    atomic_bytes(task/"answer.schema.json",schema)
    atomic_bytes(task/"AGENTS.md",instructions.replace(b"\n",os.linesep.encode()))
    return digest(content)



@contextmanager
def execution_lock(folder):
    locks=folder.parent/".locks"
    locks.mkdir(exist_ok=True)
    with (locks/f"{folder.name}.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name=="nt":
            import msvcrt
            try:
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            except OSError as exc:
                raise ValueError(f"Run {folder.name} is already executing") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError as exc:
                raise ValueError(f"Run {folder.name} is already executing") from exc
        yield


def execute(folder,dataset,runtime,*,retry_failed=False,concurrency=1,attempt_limit=None):
    """Run the pending questions of a prepared package. `concurrency` questions run at once (1: one after the
    other). `attempt_limit` caps the attempts the package may hold after this call, recovered ones included."""
    if type(concurrency) is not int or concurrency<1:
        raise ValueError("concurrency must be a positive integer")
    with execution_lock(folder):
        catalog=read(folder/"evidence.json")
        config,manifest=check_run_header(folder,catalog,dataset)
        # Only previously unindexed receipts can be added during crash recovery.
        for entry in catalog["attempts"]:
            receipt=package_path(folder,entry["path"]+"/evidence.json")
            if file_hash(receipt)!=entry["sha256"]:
                raise ValueError(f"{entry['path']}: committed attempt changed")
        finalize(folder,dataset)
        loaded=load_run(folder,dataset)
        if loaded["state"]=="complete":
            return "complete"
        snapshot_id=catalog["default_snapshot"]
        if snapshot_id is None:
            raise ValueError("This run has no runnable local snapshot")
        solver=folder/"solver/snapshots"/snapshot_id
        instructions=(solver/"task-instructions.txt").read_bytes()
        plan=read(solver/"launch.template.json")
        if plan!=portable_launch(config["model"],config["reasoning_effort"],instructions):
            raise ValueError("Effective launch settings changed since preparation")
        for rel,expected in catalog["snapshots"][snapshot_id].items():
            if file_hash(solver/rel)!=expected:
                raise ValueError("Frozen snapshot changed")
            if rel.startswith("runner/"):
                name=Path(rel).stem
                current=(ROOT/"scripts"/name if (ROOT/"scripts"/name).is_file()
                         else ROOT/"src/financial_agent_harness_lab"/name)
                if file_hash(current)!=expected:
                    raise ValueError(f"Runner code changed since preparation: {name}")
        template=(solver/"prompt.txt").read_bytes()
        if template.count(b"<PYTHON_EXE>")!=1:
            raise ValueError("Invalid runtime placeholder in frozen prompt")
        prompt=template.replace(b"<PYTHON_EXE>",str(runtime.python).encode())
        schema=(solver/"answer.schema.json").read_bytes()
        runtime_tag=fingerprint({key:runtime.metadata.get(key) for key in
                                ("codex_cli","python_version","platform","executable_sha256","global_instruction_hashes")})
        previous=loaded["attempts"]
        if any(row.get("runtime_fingerprint")!=runtime_tag for row in previous):
            raise ValueError("Runtime fingerprints changed. Prepare a new run to use another runtime.")
        scratch_root=Path(tempfile.gettempdir()).resolve()/"fahl-attempts"/digest(str(folder.resolve()).encode())[:16]
        raw_root=artifacts_dir(options()).resolve()
        if raw_root.is_relative_to(ROOT) and not raw_root.is_relative_to(ROOT/"workspaces"):
            raise ValueError("Private raw evidence must use workspaces/ or a directory outside the repository")
        private=raw_root/".withheld"
        pending=[]
        for item in manifest["selection"]:
            uid=item["uid"]
            attempts=[row for row in previous if row["uid"]==uid]
            if any(row["status"] in OK for row in attempts):
                continue
            next_id=f"a{len(attempts)+1:03}"
            scratch=scratch_root/f"{uid}-{next_id}"
            if (scratch/"plan.json").is_file():
                if read(scratch/"plan.json")["runtime_fingerprint"]!=runtime_tag:
                    raise ValueError("An interrupted attempt requires its original runtime to resume")
                inflight=(scratch/"invocation.json").is_file() and read(scratch/"invocation.json")["status"]=="running"
                restricted=publish_attempt(folder,scratch,item)
                if inflight:
                    print(f"Recovered partial evidence for {uid}. Private scratch retained at {scratch}.")
                elif restricted:
                    private.mkdir(parents=True,exist_ok=True)
                    shutil.move(str(scratch),str(private/f"{scratch_root.name}-{scratch.name}"))
                else:
                    shutil.rmtree(scratch)
                finalize(folder,dataset)
                # Recovered terminal attempts are not reissued on this invocation.
                continue
            if attempts and not retry_failed:
                continue
            pending.append((item,next_id,scratch))
        if attempt_limit is not None:
            # Attempts recovered above already count; never start more than the package may still hold.
            pending=pending[:max(0,attempt_limit-len(read(folder/"evidence.json")["attempts"]))]

        def launch(item,next_id,scratch):
            uid=item["uid"]
            scratch.mkdir(parents=True,exist_ok=True)
            task=scratch/"task"
            # A scratch directory without a plan has not launched Codex.
            checksum=setup_task(task,dataset[item["split"],uid],schema,instructions)
            if checksum!=catalog["payload_sha256"][uid]:
                raise ValueError("Frozen task payload changed")
            aliases={str(task):"<TASK_DIR>",str(runtime.codex):"<CODEX_EXE>",
                     str(runtime.python):"<PYTHON_EXE>",str(runtime.python.parent):"<PYTHON_ROOT>",
                     str(ROOT):"<REPOSITORY_ROOT>",str(scratch):"<ATTEMPT_DIR>",str(Path.home()):"<USER_HOME>"}
            for label,marker in (("home","<CODEX_HOME>"),("shell","<SYSTEM_CMD>")):
                path=getattr(runtime,label,None)
                if path is not None:
                    aliases[str(path)]=marker
            atomic_json(scratch/"plan.json",{"snapshot":snapshot_id,"attempt_id":next_id,"aliases":aliases,
                         "runtime_fingerprint":runtime_tag,
                         "settings":{"model":config["model"],"effort":config["reasoning_effort"]}})
            capture(scratch,task,item,config,prompt,instructions,plan["configuration"],runtime)

        def publish(item,scratch):
            # The run package is written only here, by the calling thread.
            if not (scratch/"plan.json").is_file():
                return
            restricted=publish_attempt(folder,scratch,item)
            if restricted:
                private.mkdir(parents=True,exist_ok=True)
                shutil.move(str(scratch),str(private/f"{scratch_root.name}-{scratch.name}"))
            else:
                shutil.rmtree(scratch)
            finalize(folder,dataset)

        if concurrency==1:
            for item,next_id,scratch in pending:
                try:
                    launch(item,next_id,scratch)
                finally:
                    publish(item,scratch)
        else:
            run_parallel(pending,launch,publish,concurrency)
        runtime.verify(full=True)
        return load_run(folder,dataset)["state"]


def run_parallel(pending,launch,publish,concurrency):
    """Up to `concurrency` launches at once in worker threads, each in its own scratch directory. Publication
    stays in the calling thread. After a failure or interruption no new question starts; questions already
    running are awaited and published, then the first error is raised."""
    from concurrent.futures import FIRST_COMPLETED,ThreadPoolExecutor,wait
    queue,running,error=list(pending),{},None
    pool=ThreadPoolExecutor(max_workers=concurrency,thread_name_prefix="solver")
    try:
        while running or (queue and error is None):
            while queue and error is None and len(running)<concurrency:
                entry=queue.pop(0)
                running[pool.submit(launch,*entry)]=entry
            try:
                done,_=wait(running,return_when=FIRST_COMPLETED)
            except BaseException as exc:
                error=error or exc
                done,_=wait(running)
            for future in done:
                item,_,scratch=running.pop(future)
                try:
                    future.result()
                except BaseException as exc:
                    error=error or exc
                publish(item,scratch)
    finally:
        pool.shutdown(wait=True,cancel_futures=True)
    if error is not None:
        raise error

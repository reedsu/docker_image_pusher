"""Execute a previously validated plan, serially, with bounded retries."""
from collections import deque
import json
import os
import re
import tempfile
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from plan_sync import destination_id
from sync_errors import CommandError, GlobalError

MIN_BYTES = 8 * 1024**3
DELAYS = (10, 30)

def capture(args, timeout=30):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout).strip()

def logged(args, stage, timeout, password=None):
    tail = deque(maxlen=80)
    pushed = set()
    process = subprocess.Popen(args, stdin=subprocess.PIPE if password is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               errors="replace", bufsize=1, start_new_session=True)
    def drain():
        for line in process.stdout:
            if password is not None:
                line = line.replace(password, "***")
            tail.append(line)
            if stage=="push":
                match=re.fullmatch(r"\S+: digest: (sha256:[a-f0-9]{64}) size: \d+\s*",line)
                if match:
                    pushed.add(match[1])
            print(line, end="", flush=True)
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        if password is not None:
            process.stdin.write(password + "\n")
            process.stdin.close()
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        code = 124
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        reader.join(timeout=10)
    if code:
        raise CommandError(stage, code, "".join(tail))
    return next(iter(pushed)) if len(pushed)==1 else None

def classify(exc):
    text = re.sub(r"\bsha256:[a-f0-9]{64}\b", "", exc.tail)
    text = "\n".join(line for line in text.splitlines() if not re.search(r"copying blob|pulling fs layer|download complete|pull complete|: preparing$|: waiting$|: pushed$", line))
    if any(x in text for x in ("no space left", "disk quota exceeded", "read-only file system",
                                "cannot connect to the docker daemon", "error during connect")):
        return "global"
    if exc.stage == "login" and any(x in text for x in ("unauthorized","authentication required","denied","invalid credentials","incorrect username","incorrect password")):
        return "global"
    if exc.stage in ("push", "skopeo-copy") and any(x in text for x in ("unauthorized", "authentication required", "denied: requested access", "requested access to the resource is denied", "access denied", "invalid credentials")):
        return "global"
    if any(x in text for x in ("manifest unknown", "manifest for", "no matching manifest",
                                "not found", "invalid reference format", "unauthorized", "pull access denied")):
        return "permanent"
    if exc.code != 124 and any(x in text for x in ("blob type invalid", "unsupported media type", "manifest invalid", "unsupported manifest", "manifest type not supported", "compression format not supported")):
        return "compatibility"
    if exc.code == 124 or re.search(r"\b(?:http(?:/\d(?:\.\d)?)?\s+|(?:status(?: code)?|response(?: status)?)\s*[:=]?\s*)(?:429|502|503|504)\b|\b(?:429 too many requests|502 bad gateway|503 service unavailable|504 gateway timeout)\b|^\s*(?:429|502|503|504)\s*$", text) or any(x in text for x in ("timeout", "timed out", "connection reset",
          "connection refused", "temporary failure", "unexpected eof", "too many requests",
          "toomanyrequests", "tls handshake", "i/o timeout", "eof")):
        return "temporary"
    return "global" if exc.stage == "login" else "permanent"

def retry(operation, stage):
    for attempt in range(len(DELAYS)+1):
        try:
            return operation()
        except CommandError as exc:
            kind = classify(exc)
            if kind == "global":
                raise GlobalError(f"{stage}: storage, daemon or registry authentication failure") from exc
            if kind != "temporary" or attempt == len(DELAYS):
                raise
            print(f"{stage}: transient error; retry {attempt+1} after {DELAYS[attempt]}s", flush=True)
            time.sleep(DELAYS[attempt])

def retry_budgeted(operation, stage, budget_seconds):
    """One total transfer-stage budget, including all retries and backoff."""
    deadline = time.monotonic() + budget_seconds
    last = None
    for attempt in range(len(DELAYS)+1):
        remaining = deadline-time.monotonic()
        if remaining <= 0:
            raise last or CommandError(stage,124,"retry budget exhausted")
        try:
            return operation(remaining)
        except CommandError as exc:
            last = exc
            kind = classify(exc)
            if kind == "global":
                raise GlobalError(f"{stage}: storage, daemon or registry authentication failure") from exc
            if kind != "temporary" or attempt == len(DELAYS):
                raise
            delay = DELAYS[attempt]
            if deadline-time.monotonic() <= delay+1:
                print(f"{stage}: total retry budget exhausted",flush=True)
                raise
            print(f"{stage}: transient error; retry {attempt+1} after {delay}s (shared time budget)",flush=True)
            time.sleep(delay)

def login_registry(registry,user,password):
    retry(lambda: logged(["docker","login","--username",user,"--password-stdin",registry],"login",60,password),"login")

def disk_check():
    try:
        root = capture(["docker", "info", "--format", "{{.DockerRootDir}}"])
        if not root.startswith("/"):
            raise ValueError("Unknown Docker root")
        paths = ["/", root]
        if Path("/var/lib/containerd").is_dir():
            paths.append("/var/lib/containerd")
        for path in dict.fromkeys(paths):
            free = int(capture(["sudo", "-n", "df", "-B1", "--output=avail", path]).splitlines()[-1])
            inodes = int(capture(["sudo", "-n", "df", "--output=iavail", path]).splitlines()[-1])
            print(f"Disk {path}: {free / 1024**3:.1f} GiB, {inodes} inodes free", flush=True)
            if free < MIN_BYTES or inodes < 10000:
                raise GlobalError(f"Insufficient disk or inodes at {path}")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise GlobalError("Cannot verify Docker storage capacity") from exc

def inspect(ref):
    result = subprocess.run(["docker", "image", "inspect", ref], capture_output=True, text=True, timeout=30)
    if result.returncode:
        if "no such image" in result.stderr.lower() or "no such object" in result.stderr.lower():
            return None
        raise GlobalError("Cannot inspect Docker image")
    return json.loads(result.stdout)[0]

def remove_new(ref, existed):
    if not existed and inspect(ref) is not None:
        # Remove only the named reference created by this task, never global prune.
        logged(["docker", "image", "rm", ref], "cleanup", 120)

def copy_one(row, registry, namespace, pull_seconds, push_seconds):
    source, platform = row["source"], row["platform"]
    target = registry + "/" + namespace + "/" + row["target"]
    disk_check()
    source_existed = inspect(source) is not None
    target_existed = inspect(target) is not None
    platform_args = ["--platform", platform] if platform else []
    try:
        retry_budgeted(lambda remaining: logged(["docker", "pull", *platform_args, source], "pull", remaining), "pull", pull_seconds)
        image = inspect(source)
        if image is None:
            raise CommandError("inspect", 1, "pulled image not found")
        if platform:
            requested = platform.split("/")
            if (image.get("Os"), image.get("Architecture")) != tuple(requested[:2]):
                raise CommandError("platform", 1, "pulled image architecture mismatch")
            if len(requested) == 3 and image.get("Variant") and image["Variant"] != requested[2]:
                raise CommandError("platform", 1, "pulled image variant mismatch")
        # Tag by image ID so digest-pinned inputs also work. Explicit platform on
        # push prevents a multi-platform index from changing legacy ARM tag semantics.
        logged(["docker", "tag", image["Id"], target], "tag", 60)
        return retry_budgeted(lambda remaining: logged(["docker", "push", *platform_args, target], "push", remaining), "push", push_seconds)
    finally:
        cleanup_failed = False
        for ref, existed in ((target, target_existed), (source, source_existed)):
            try:
                remove_new(ref, existed)
            except (CommandError, GlobalError, OSError, subprocess.SubprocessError):
                cleanup_failed = True
                print("Local reference cleanup failed", flush=True)
        disk_check()
        if cleanup_failed:
            raise GlobalError("Could not safely clean local image references")

def bounded_minutes(name):
    raw = os.environ.get(name, "30")
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 120:
        raise ValueError(f"{name} must be an integer in 1..120")
    return int(raw) * 60

def write_summary(results, rows):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        good = sum(x[1] == "success" for x in results)
        skipped = sum(x[1] == "skipped" for x in results)
        bad = sum(x[1] == "failed" for x in results)
        out.write(f"\n## Copy results\n\nSuccess: **{good}** | Unchanged: **{skipped}** | Failed: **{bad}** | Not run: **{len(rows)-len(results)}**\n\n")
        out.write("| Image | Platform | Result | Seconds | Reason |\n|---|---|---|---:|---|\n")
        for row, state, seconds, reason in results:
            out.write(f"| {row['source']} | {row['platform'] or 'default'} | {state} | {seconds} | {reason} |\n")
        for row in rows[len(results):]:
            out.write(f"| {row['source']} | {row['platform'] or 'default'} | not run | 0 | earlier global error |\n")

def persist_results(plan,rows,results,engine,finished=False,proofs=None):
    """Atomic credential-free progress; unprocessed entries remain explicit."""
    done = {row["target"]: (state, seconds, reason) for row,state,seconds,reason in results}
    entries = []
    for row in rows:
        state,seconds,reason = done.get(row["target"],("not_run",0,"not executed"))
        entry={**row,"state":state,"seconds":seconds,"reason":reason}
        if state in ("success","skipped") and row["target"] in (proofs or {}):
            entry["proof"]=proofs[row["target"]]
        entries.append(entry)
    report = {"schema":2,"repository":plan.get("repository"),"destination":plan["destination"],"sha":plan["sha"],"run_id":plan["run_id"],
              "attempt":plan["attempt"],"mode":plan["mode"],"engine":engine,
              "finished":finished,"results":entries}
    path = Path(os.environ["RUNNER_TEMP"])/"image-sync-plan"/"sync-results.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(report,indent=2)+"\n")
    temp.replace(path)

def main():
    plan = json.loads((Path(os.environ["RUNNER_TEMP"]) / "image-sync-plan" / "plan.json").read_text())
    if plan["destination"] != destination_id() or plan["sha"] != os.environ["GITHUB_SHA"]:
        raise GlobalError("Plan identity changed")
    registry = os.environ["ALIYUN_REGISTRY"].strip()
    namespace = os.environ["ALIYUN_NAME_SPACE"].strip()
    user = os.environ["ALIYUN_REGISTRY_USER"]
    password = os.environ["ALIYUN_REGISTRY_PASSWORD"]
    pull_seconds = bounded_minutes("PULL_TIMEOUT_MINUTES")
    push_seconds = bounded_minutes("PUSH_TIMEOUT_MINUTES")
    if not user or not password:
        raise GlobalError("Missing destination credentials")
    engine = os.environ.get("SYNC_ENGINE", "docker")
    if engine not in ("docker", "auto"):
        raise ValueError("SYNC_ENGINE must be docker or auto")
    rows = plan["pending"]
    results = []
    global_failure = False
    auth_dir = None
    hybrid = None
    proofs={}
    try:
        persist_results(plan,rows,results,engine,proofs=proofs)
        disk_check()
        login_registry(registry,user,password)
        if engine == "auto":
            from sync_hybrid import Hybrid
            auth_dir = tempfile.TemporaryDirectory(prefix="image-sync-auth-")
            hybrid = Hybrid(registry, namespace, str(Path(auth_dir.name) / "auth.json"), pull_seconds, push_seconds)
            proof_path=Path(os.environ["RUNNER_TEMP"])/"image-sync-plan"/"transfer-proofs.json"
            if proof_path.is_file():
                try:
                    hybrid.proofs=json.loads(proof_path.read_text())
                    if not isinstance(hybrid.proofs,dict): hybrid.proofs={}
                except (OSError,ValueError):
                    hybrid.proofs={}
            hybrid.login(user, password)
        for index, row in enumerate(rows, 1):
            print(f"\n[{index}/{len(rows)}] {row['source']} ({row['platform'] or 'default'})", flush=True)
            start = time.monotonic()
            state, reason = "success", "-"
            try:
                if hybrid:
                    state, reason = hybrid.copy(row)
                    if hybrid.last_proof is not None:
                        proofs[row["target"]]=hybrid.last_proof
                else:
                    copy_one(row, registry, namespace, pull_seconds, push_seconds)
            except GlobalError:
                state, reason, global_failure = "failed", "global storage/daemon/auth/cleanup error", True
            except CommandError as exc:
                kind = classify(exc)
                state, reason = "failed", f"{exc.stage}: exit {exc.code} ({kind})"
                global_failure = kind == "global"
            except (OSError, ValueError, subprocess.SubprocessError):
                state, reason, global_failure = "failed", "unexpected local command error", True
            seconds = round(time.monotonic()-start,3)
            results.append((row,state,seconds,reason))
            print(f"RESULT {index}/{len(rows)} {row['source']} {state} {seconds:.3f}s: {reason}",flush=True)
            persist_results(plan,rows,results,engine,proofs=proofs)
            if global_failure:
                break
    except (CommandError, GlobalError, OSError, ValueError, subprocess.SubprocessError):
        print("Global setup or authentication failure; no further images will run", flush=True)
        global_failure = True
    finally:
        try:
            persist_results(plan,rows,results,engine,finished=True,proofs=proofs)
            write_summary(results, rows)
        finally:
            if auth_dir is not None:
                auth_dir.cleanup()
            subprocess.run(["docker", "logout", registry], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
    if global_failure or len(results) != len(rows) or any(x[1] not in ("success", "skipped") for x in results):
        raise SystemExit(1)

if __name__ == "__main__":
    # Reuse the running CLI module when sync_hybrid imports it.
    sys.modules.setdefault("sync_images",sys.modules[__name__])
    main()

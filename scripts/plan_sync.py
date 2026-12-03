"""Plan serial registry copies without shell interpolation. Run only on main."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

SCHEMA = 1
PLAN_PREFIX = "sync-plan-v1-attempt-"
BASE_PREFIX = "sync-baseline-v1-attempt-"
RESULT_PREFIX = "sync-results-v1-attempt-"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
REF = re.compile(r"[a-z0-9][a-z0-9._:/-]*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[a-f0-9]{64})?")
PLATFORM = re.compile(r"[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9_.-]+)?")
REPO_NAME = re.compile(r"[a-z0-9]+(?:[._-]+[a-z0-9]+)*")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
# Match the legacy namespace rule, including docker.io/nginx.
def parse_line(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    fields = line.split()
    platform = ""
    if len(fields) == 2 and fields[0].startswith("--platform="):
        platform, source = fields[0].split("=", 1)[1], fields[1]
    elif len(fields) == 3 and fields[0] == "--platform":
        platform, source = fields[1:]
    elif len(fields) == 1:
        source = fields[0]
    else:
        raise ValueError("Only an image reference and optional --platform are allowed")
    if (len(fields) > 1 and not PLATFORM.fullmatch(platform)) or not REF.fullmatch(source):
        raise ValueError("Invalid platform or image reference")
    base, at, digest = source.partition("@")
    components = base.split("/")
    last = components[-1]
    name, colon, tag = last.partition(":")
    tag = tag if colon else "latest"
    if not REPO_NAME.fullmatch(name) or not TAG.fullmatch(tag):
        raise ValueError("Invalid image name/tag")
    if any(not x or x in (".", "..") for x in components):
        raise ValueError("Invalid image path")
    if not colon and not at:
        source += ":latest"
    namespace = components[1] if len(components) == 3 else components[0] if len(components) == 2 else ""
    return {"source": source, "platform": platform, "name": name,
            "tag": tag, "namespace": namespace}

def mappings(text):
    entries = {}
    for number, line in enumerate(text.splitlines(), 1):
        try:
            row = parse_line(line)
        except ValueError as exc:
            raise ValueError(f"images.txt line {number}: {exc}") from None
        if row:
            entries[(row["source"], row["platform"])] = row
    namespaces = {}
    for row in entries.values():
        namespaces.setdefault(row["name"], set()).add(row["namespace"])
    targets = {}
    for row in entries.values():
        prefix = row["platform"].replace("/", "_") + "_" if row["platform"] else ""
        ns = row["namespace"]
        if len(namespaces[row["name"]]) > 1 and ns:
            prefix += ns + "_"
        target = prefix + row["name"] + ":" + row["tag"]
        if not REPO_NAME.fullmatch(target.split(":")[0]):
            raise ValueError("Legacy destination name is invalid; resolve the namespace collision")
        entry = {"source": row["source"], "platform": row["platform"], "target": target}
        if target in targets and targets[target] != entry:
            raise ValueError(f"Destination collision: {target}; resolve the image list before syncing")
        targets[target] = entry
    # Keep input order for execution; normalize snapshots separately.
    return list(targets.values())

def normalized(rows):
    return sorted(rows, key=lambda row: (row["target"], row["source"], row["platform"]))

def select(rows, query):
    requested = []
    for line in re.split(r"[,\n]", query):
        if not line.strip():
            continue
        row = parse_line(line)
        if not row:
            raise ValueError("Selected input must contain image references, not comments")
        key = (row["source"], row["platform"])
        if key not in {(x["source"], x["platform"]) for x in rows}:
            raise ValueError("Selected image/platform is not in images.txt")
        requested.append(key)
    if not requested:
        raise ValueError("Specify at least one image for selected mode")
    return [x for x in rows if (x["source"], x["platform"]) in requested]

def incremental(rows, baseline, dirty=()):
    if baseline is None:
        return list(rows)
    old = {x["target"]: x for x in baseline}
    dirty = set(dirty)
    return [x for x in rows if old.get(x["target"]) != x or x["target"] in dirty]

def command(args, timeout=60):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout)

def api(path):
    return json.loads(command(["gh", "api", path]))

def current_mapping(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid commit SHA")
    return normalized(mappings(command(["git", "show", sha + ":images.txt"])))

def destination_id():
    registry = os.environ.get("ALIYUN_REGISTRY", "").strip()
    namespace = os.environ.get("ALIYUN_NAME_SPACE", "").strip()
    if not registry or not namespace:
        raise ValueError("Missing destination registry/namespace secrets")
    if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", registry):
        raise ValueError("Invalid destination registry")
    if not REPO_NAME.fullmatch(namespace):
        raise ValueError("Invalid destination namespace")
    return hashlib.sha256((registry + "/" + namespace).encode()).hexdigest()

def record(rows, pending, mode, identity):
    return {"schema": SCHEMA, **identity, "mode": mode, "mapping": normalized(rows),
            "pending": normalized(pending)}

def validate(data, run, identity, baseline=False):
    expected = {"schema": SCHEMA, "repository": identity["repository"],
                "destination": identity["destination"], "sha": run["head_sha"],
                "run_id": str(run["id"]), "attempt": str(run["run_attempt"])}
    if not isinstance(data, dict) or any(data.get(k) != v for k,v in expected.items()):
        raise ValueError("Snapshot identity mismatch: "+",".join(k for k,v in expected.items() if not isinstance(data,dict) or data.get(k)!=v))
    rows = current_mapping(run["head_sha"])
    if data.get("mapping") != rows:
        raise ValueError("Snapshot does not match its source commit")
    pending = data.get("pending")
    if not isinstance(pending, list) or any(x not in rows for x in pending):
        raise ValueError("Invalid snapshot pending list")
    if data.get("mode") not in ("full", "incremental", "selected", "stale"):
        raise ValueError("Invalid snapshot mode")
    if baseline and (data["mode"] not in ("full", "incremental") or run.get("conclusion") != "success"):
        raise ValueError("Not a completed global baseline")
    return data

def read_artifact(run,identity,name,filename):
    """Download by exact run-scoped artifact ID, with named CLI fallback."""
    repo=identity["repository"]
    artifacts=api(f"repos/{repo}/actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
    matches=[a for a in artifacts if a.get("name")==name and a.get("expired") is False]
    if len(matches)!=1:
        raise ValueError("Missing or ambiguous artifact")
    artifact=matches[0]
    aid=artifact["id"]
    if not isinstance(aid,int) or aid<=0:
        raise ValueError("Invalid artifact ID")
    owner=artifact.get("workflow_run")
    if owner and (owner.get("id")!=run["id"] or owner.get("head_sha")!=run["head_sha"] or owner.get("head_branch")!="main"):
        raise ValueError("Artifact run identity mismatch")
    size=artifact.get("size_in_bytes")
    if not isinstance(size,int) or not 0<size<=2_000_000:
        raise ValueError("Invalid artifact archive size")
    try:
        archive=subprocess.check_output(["gh","api",f"repos/{repo}/actions/artifacts/{aid}/zip"],
                                        stderr=subprocess.DEVNULL,timeout=90)
    except (OSError,subprocess.SubprocessError) as exc:
        print(f"Artifact {aid}: direct download unavailable ({type(exc).__name__})",flush=True)
        archive=None
    if archive is not None and not zipfile.is_zipfile(io.BytesIO(archive)):
        print(f"Artifact {aid}: direct response not a ZIP",flush=True)
        archive=None
    if archive is not None:
        if len(archive)!=size:
            raise ValueError("Artifact archive size mismatch")
        expected=artifact.get("digest")
        if expected is not None and expected!="sha256:"+hashlib.sha256(archive).hexdigest():
            raise ValueError("Artifact archive digest mismatch")
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            if z.namelist()!=[filename] or z.getinfo(filename).file_size>2_000_000:
                raise ValueError("Unexpected artifact contents")
            data=json.loads(z.read(filename))
        print(f"Artifact {aid}: downloaded {filename}",flush=True)
        return data
    # Older CLI transport may not return binary content from the API.
    # Do not bypass archive hash failures with this fallback.
    with tempfile.TemporaryDirectory() as directory:
        command(["gh","run","download",str(run["id"]),"--repo",repo,"--name",name,"--dir",directory],90)
        path=Path(directory)/filename
        if not path.is_file() or path.is_symlink() or path.stat().st_size>2_000_000:
            raise ValueError("Missing or oversized artifact file")
        data=json.loads(path.read_text())
        print(f"Artifact {aid}: named download decoded {filename} (archive hash unavailable)",flush=True)
        return data

def history_error(run,kind,exc):
    safe={"Snapshot does not match its source commit","Invalid snapshot pending list","Invalid snapshot mode",
          "Not a completed global baseline","Missing or ambiguous artifact","Invalid artifact ID",
          "Artifact run identity mismatch","Invalid artifact archive size","Artifact archive size mismatch",
          "Artifact archive digest mismatch","Unexpected artifact contents","Missing or oversized artifact file",
          "Incomplete result","Result identity mismatch","Result destination mismatch","Unknown engine",
          "Result count mismatch","Result mapping mismatch","Unknown result state"}
    message=type(exc).__name__
    if type(exc) is ValueError:
        value=str(exc)
        if value in safe or re.fullmatch(r"Snapshot identity mismatch: (?:schema|repository|destination|sha|run_id|attempt)(?:,(?:schema|repository|destination|sha|run_id|attempt))*",value):
            message=value
    print(f"History run {run['id']} {kind} rejected: {message}",flush=True)

def load_record(run,identity,baseline=False):
    name=(BASE_PREFIX if baseline else PLAN_PREFIX)+str(run["run_attempt"])
    try:
        data=validate(read_artifact(run,identity,name,"plan.json"),run,identity,baseline)
        print(f"History run {run['id']}: {'baseline' if baseline else 'plan'} validated",flush=True)
        return data
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError,zipfile.BadZipFile) as exc:
        history_error(run,"baseline" if baseline else "plan",exc)
        return None

def execution_key(repo,run):
    """Order by execution time, never metadata modification time.

    A rerun keeps its original run ID and creation time. Resolve its latest
    attempt's own job timestamps; if not provable, history is unsafe.
    """
    attempt=run["run_attempt"]
    if not isinstance(attempt,int) or isinstance(attempt,bool) or attempt<1:
        raise ValueError("Invalid run attempt")
    created=run["created_at"]
    pattern=r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
    if not isinstance(created,str) or not re.fullmatch(pattern,created):
        raise ValueError("Invalid run timestamp")
    if attempt==1:
        return created,run["id"]
    result=api(f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")
    jobs=result["jobs"]
    if not jobs or result["total_count"]!=len(jobs):
        raise ValueError("Incomplete rerun execution history")
    # Prefer production job start; partial reruns can omit the production job,
    # so use the latest job start in that case. Do not trust updated_at.
    build=[j for j in jobs if j.get("name")=="Pull"]
    candidates=build or jobs
    times=[j.get("started_at") for j in candidates if j.get("started_at")]
    if not times or any(not isinstance(t,str) or not re.fullmatch(pattern,t) or t<created for t in times):
        raise ValueError("Unverified rerun execution timestamp")
    return max(times),run["id"]

def completed_runs(repo,identity):
    endpoint=f"repos/{repo}/actions/workflows/docker.yaml/runs?branch=main&status=completed&per_page=100"
    # Old runs can be re-executed. Do not silently drop them just because
    # their original creation time is beyond the first page.
    runs=[]
    for page in range(1,11):
        response=api(endpoint+f"&page={page}")
        batch=response["workflow_runs"]
        runs.extend(batch)
        if len(runs)>=response["total_count"]:
            break
        if len(batch)!=100:
            raise ValueError("Incomplete workflow history")
    else:
        raise ValueError("Workflow history exceeds safe scan limit")
    if len({r["id"] for r in runs})!=len(runs):
        raise ValueError("Workflow history changed during pagination")
    runs=[x for x in runs if str(x["id"])!=identity["run_id"]
          and x["event"] in ("push","workflow_dispatch") and x["head_branch"]=="main"
          and x.get("status")=="completed"]
    return sorted(runs,key=lambda x:execution_key(repo,x),reverse=True)

def artifact_names(repo,run):
    return {a["name"] for a in api(f"repos/{repo}/actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
            if not a["expired"]}

def prewrite_cancelled(repo,run):
    """Only waive missing-plan compensation with affirmative attempt-specific proof.
    Narrow case: prerequisite test did not pass; production job never started.
    Unknown workflows, multiple attempts or incomplete API responses stay conservative.
    """
    if run.get("conclusion")!="cancelled" or run.get("run_attempt")!=1:
        return False
    try:
        sha=run["head_sha"]
        if not re.fullmatch(r"[0-9a-f]{40}",sha):
            return False
        workflow=command(["git","show",sha+":.github/workflows/docker.yaml"])
        required=("    needs: test\n","name: Pull\n","name: Validate sync logic\n",
                  "name: Persist attempted plan before any registry writes\n","run: python3 scripts/sync_images.py\n")
        if not all(x in workflow for x in required):
            return False
        result=api(f"repos/{repo}/actions/runs/{run['id']}/attempts/1/jobs?per_page=100")
        jobs=result["jobs"]
        if result["total_count"]!=2 or len(jobs)!=2:
            return False
        by_name={j["name"]:j for j in jobs}
        test,build=by_name["Validate sync logic"],by_name["Pull"]
        return (test["status"]=="completed" and test["conclusion"] in ("cancelled","failure")
                and build["status"]=="completed" and build["conclusion"] in ("cancelled","skipped")
                and build.get("steps")==[])
        # GitHub can assign a started_at timestamp to a cancelled job with zero steps.
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):
        return False

def validate_results(data,plan):
    if not isinstance(data,dict) or data.get("schema") not in (1,2) or data.get("finished") is not True:
        raise ValueError("Incomplete result")
    if any(data.get(k)!=plan[k] for k in ("sha","run_id","attempt","mode")):
        raise ValueError("Result identity mismatch")
    if data.get("schema")==2 and any(data.get(k)!=plan.get(k) for k in ("repository","destination")):
        raise ValueError("Result destination mismatch")
    if data.get("engine") not in ("docker","auto"):
        raise ValueError("Unknown engine")
    entries=data["results"]
    if not isinstance(entries,list) or len(entries)!=len(plan["pending"]):
        raise ValueError("Result count mismatch")
    expected={r["target"]:r for r in plan["pending"]}
    actual={}
    for entry in entries:
        row={k:entry[k] for k in ("source","platform","target")}
        if row["target"] in actual or expected.get(row["target"])!=row:
            raise ValueError("Result mapping mismatch")
        if entry["state"] not in ("success","skipped","failed","not_run"):
            raise ValueError("Unknown result state")
        actual[row["target"]]=entry
    return data

def load_results(run,identity,plan):
    try:
        data=validate_results(read_artifact(run,identity,RESULT_PREFIX+str(run["run_attempt"]),"sync-results.json"),plan)
        print(f"History run {run['id']}: results validated",flush=True)
        return data
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError,zipfile.BadZipFile) as exc:
        history_error(run,"results",exc)
        return None

def proof_valid(proof):
    return (isinstance(proof,dict) and proof.get("kind")=="docker-push-v1"
            and all(isinstance(proof.get(k),str) and DIGEST.fullmatch(proof[k])
                    for k in ("source_manifest","target_manifest","config")))

def load_proofs(repo,identity,rows):
    """Reuse only authenticated main workflow artifacts paired with validated plans.
    Proofs are hints: live source and destination digests must still match.
    No historical proof is inferred from metadata or older logs.
    """
    wanted={r["target"]:r for r in rows}
    proofs={}
    try:
        for run in completed_runs(repo,identity)[:12]:
            names=artifact_names(repo,run)
            attempt=str(run["run_attempt"])
            if not {PLAN_PREFIX+attempt,RESULT_PREFIX+attempt} <= names:
                continue
            plan=load_record(run,identity)
            if plan is None:
                continue
            report=load_results(run,identity,plan)
            if not report or report["schema"]!=2 or report["engine"]!="auto":
                continue
            for entry in report["results"]:
                target=entry["target"]
                if target in proofs or target not in wanted:
                    continue
                if any(entry[k]!=wanted[target][k] for k in ("source","platform","target")):
                    continue
                if entry["state"] in ("success","skipped") and proof_valid(entry.get("proof")):
                    proofs[target]=entry["proof"]
            if len(proofs)==len(wanted):
                break
    except (OSError,KeyError,ValueError,TypeError,subprocess.SubprocessError):
        print("Proof history unavailable; use strict digest checks",flush=True)
    print(f"Loaded {len(proofs)} verified transfer proof(s)",flush=True)
    return proofs

def history(repo, identity):
    try:
        runs=completed_runs(repo,identity)
        current={r["target"]:r for r in current_mapping(identity["sha"])}
        # Newest execution affecting each target wins. An older success cannot
        # clear a newer failed or uncertain write.
        latest={}
        for run in runs:
            print(f"Inspecting history run {run['id']} ({run['conclusion' ]})",flush=True)
            # A partial rerun may omit writes from earlier attempts. Never
            # accept a rerun as a fresh baseline or narrow its compensation.
            if run["run_attempt"]!=1:
                print("Intervening rerun: use full sync",flush=True)
                return None,set()
            names=artifact_names(repo,run)
            attempt=str(run["run_attempt"])
            if run["conclusion"]=="success" and BASE_PREFIX+attempt in names:
                baseline=load_record(run,identity,baseline=True)
                if baseline is not None:
                    dirty={t for t,(row,state) in latest.items()
                           if state not in ("success","skipped") or current.get(t)!=row}
                    print(f"Using successful baseline run {run['id']}; {len(dirty)} compensation target(s)",flush=True)
                    return baseline["mapping"],dirty
            if PLAN_PREFIX+attempt not in names:
                if prewrite_cancelled(repo,run):
                    print(f"Ignoring cancelled pre-write run {run['id']}",flush=True)
                    continue
                print("An intervening run has no trustworthy plan; use full sync",flush=True)
                return None,set()
            previous=load_record(run,identity)
            if previous is None:
                return None,set()
            report=None
            if run.get("run_attempt")==1 and RESULT_PREFIX+attempt in names:
                report=load_results(run,identity,previous)
            states={x["target"]:x["state"] for x in report["results"]} if report else {}
            for row in previous["pending"]:
                latest.setdefault(row["target"],(row,states.get(row["target"],"unknown")))
        return None,set()
    except (OSError,KeyError,ValueError,TypeError,subprocess.SubprocessError) as exc:
        print(f"Cannot verify history ({type(exc).__name__}); fall back to full sync",flush=True)
        return None,set()

def ensure_no_legacy_overlap(repo, identity):
    for status in ("in_progress", "queued"):
        runs = api(f"repos/{repo}/actions/workflows/docker.yaml/runs?branch=main&status={status}&per_page=100")["workflow_runs"]
        for run in runs:
            if str(run["id"]) == identity["run_id"] or run["event"] not in ("push", "workflow_dispatch"):
                continue
            # Older workflow runs do not participate in the new concurrency lock.
            sha = run["head_sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("Unknown active workflow commit")
            if subprocess.run(["git", "cat-file", "-e", sha + ":scripts/plan_sync.py"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                raise ValueError("A legacy Docker run is active; allow it to finish before starting V1")

def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ["GITHUB_SHA"]
    identity = {"repository": repo, "sha": sha, "destination": destination_id(),
                "run_id": os.environ["GITHUB_RUN_ID"], "attempt": os.environ["GITHUB_RUN_ATTEMPT"]}
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise ValueError("Sync is allowed only on main")
    if command(["git", "rev-parse", "HEAD"]).strip() != sha:
        raise ValueError("Checkout does not match the run commit")
    rows = mappings(Path("images.txt").read_text())
    mode = os.environ.get("SYNC_MODE") or "incremental"
    if mode not in ("full", "incremental", "selected"):
        raise ValueError("Unknown sync mode")
    tip = api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"]
    if tip != sha:
        print("Stale run: no images will be changed; trigger the current main revision", flush=True)
        mode, pending = "stale", []
    else:
        ensure_no_legacy_overlap(repo, identity)
        if mode == "full":
            pending = rows
        elif mode == "selected":
            pending = select(rows, os.environ.get("SELECTED_IMAGES", ""))
        else:
            baseline, dirty = history(repo, identity)
            pending = incremental(rows, baseline, dirty)
    plan = record(rows, pending, mode, identity)
    path = Path(os.environ["RUNNER_TEMP"]) / "image-sync-plan"
    path.mkdir(exist_ok=True)
    (path / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    if pending and os.environ.get("SYNC_ENGINE")=="auto":
        (path/"transfer-proofs.json").write_text(json.dumps(load_proofs(repo,identity,pending),indent=2)+"\n")
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"needs_sync={'true' if pending else 'false'}\n")
        output.write(f"complete={'true' if mode in ('full','incremental') else 'false'}\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        summary.write(f"## Sync plan\n\nMode: **{mode}** | Planned: **{len(pending)}** | Skipped: **{len(rows)-len(pending)}**\n\n")
        if pending:
            summary.write("\n".join(f"- `{x['source']}` ({x['platform'] or 'default'}) → `{x['target']}`" for x in pending) + "\n")
    print(f"Mode {mode}: {len(pending)} of {len(rows)} images to sync", flush=True)

if __name__ == "__main__":
    main()

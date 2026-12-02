"""Plan serial registry copies without shell interpolation. Run only on main."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

SCHEMA = 1
PLAN_PREFIX = "sync-plan-v1-attempt-"
BASE_PREFIX = "sync-baseline-v1-attempt-"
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
        raise ValueError("Snapshot identity mismatch")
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

def load_record(run, identity, baseline=False):
    prefix = BASE_PREFIX if baseline else PLAN_PREFIX
    name = prefix + str(run["run_attempt"])
    try:
        with tempfile.TemporaryDirectory() as directory:
            command(["gh", "run", "download", str(run["id"]), "--repo", identity["repository"],
                     "--name", name, "--dir", directory], 90)
            path = Path(directory) / "plan.json"
            if path.stat().st_size > 2_000_000:
                raise ValueError("Oversized snapshot")
            return validate(json.loads(path.read_text()), run, identity, baseline)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None

def history(repo, identity):
    endpoint = f"repos/{repo}/actions/workflows/docker.yaml/runs?branch=main&status=completed&per_page=100"
    try:
        runs = api(endpoint)["workflow_runs"]
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        print("Cannot retrieve history; fall back to full sync", flush=True)
        return None, set()
    runs = [x for x in runs if str(x["id"]) != identity["run_id"]
            and x["event"] in ("push", "workflow_dispatch") and x["head_branch"] == "main"]
    runs.sort(key=lambda x: (x["updated_at"], x["id"]), reverse=True)
    # Only attempt downloads for runs which advertise our artifact names.
    # Legacy runs have none. Any unknown newer execution makes the baseline unsafe.
    dirty = set()
    unknown = False
    for run in runs:
        try:
            artifacts = api(f"repos/{repo}/actions/runs/{run['id']}/artifacts?per_page=100")["artifacts"]
            names = {a["name"] for a in artifacts if not a["expired"]}
        except (OSError, KeyError, ValueError, subprocess.SubprocessError):
            return None, set()
        if run["conclusion"] == "success" and BASE_PREFIX + str(run["run_attempt"]) in names:
            baseline = load_record(run, identity, baseline=True)
            if baseline is not None:
                if unknown:
                    print("An intervening run has no trustworthy plan; use full sync", flush=True)
                    return None, set()
                print(f"Using successful baseline run {run['id']}", flush=True)
                return baseline["mapping"], dirty
        if PLAN_PREFIX + str(run["run_attempt"]) in names:
            previous = load_record(run, identity)
            if previous is None:
                unknown = True
            else:
                # Conservative compensation: a prior selected or failed run may
                # have overwritten a target even if the current file was reverted.
                dirty.update(x["target"] for x in previous["pending"])
        else:
            unknown = True
        # A legacy or missing plan forces full sync; no need to search older runs.
        if unknown:
            return None, set()
    return None, set()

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

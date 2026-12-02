"""Isolated real-registry experiment. Never writes production image tags."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time

# Use the exact source digest reported by production run #70.
SOURCE_REPO = "docker.io/metacubex/mihomo"
SOURCE_DIGEST = "sha256:4c2495d705f152897a58eac410350f243835fd01ce2fe44949a571faa824d532"
PLATFORM = "linux/amd64"
TIMEOUT = 35 * 60
METHODS = [("docker5", 5), ("docker1", 1), ("skopeo", None)]

def tx_bytes():
    # Whole-runner traffic, not exclusive registry bytes. Indicative only.
    return sum(int(p.read_text()) for p in Path("/sys/class/net").glob("*/statistics/tx_bytes")
               if p.parent.parent.name != "lo")

def capture(args, env=None, timeout=90):
    return subprocess.check_output(args, env=env, timeout=timeout)

def measure(args, env=None, timeout=TIMEOUT, password=None):
    start = time.monotonic()
    before = tx_bytes()
    counts = {"pushed_lines": 0, "existing_lines": 0, "mounted_lines": 0, "skipped_blob_lines": 0}
    process = subprocess.Popen(args, env=env,
                               stdin=subprocess.PIPE if password is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", bufsize=1, start_new_session=True)
    def drain():
        for line in process.stdout:
            if password:
                line = line.replace(password, "***")
            low = line.lower()
            if re.search(r":\s*pushed\s*$", low):
                counts["pushed_lines"] += 1
            if "layer already exists" in low:
                counts["existing_lines"] += 1
            if "mounted from" in low:
                counts["mounted_lines"] += 1
            if "skipping blob" in low or ("blob" in low and "already present" in low):
                counts["skipped_blob_lines"] += 1
            print(line.rstrip(), flush=True)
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
    return {"exit_code": code, "seconds": round(time.monotonic()-start, 3),
            "runner_tx_bytes": max(0, tx_bytes()-before), **counts}

def require(result, stage):
    if result["exit_code"]:
        raise RuntimeError(f"{stage} exit {result['exit_code']}")

def raw(ref, env):
    return capture(["skopeo", "inspect", "--raw", "docker://" + ref], env)

def config(ref, env):
    return json.loads(capture(["skopeo", "inspect", "--config", "docker://" + ref], env))

def pin_source(env):
    top = SOURCE_REPO + "@" + SOURCE_DIGEST
    manifest = json.loads(raw(top, env))
    if "manifests" in manifest:
        matches = [x["digest"] for x in manifest["manifests"]
                   if x.get("platform", {}).get("os") == "linux"
                   and x.get("platform", {}).get("architecture") == "amd64"]
        if len(matches) != 1:
            raise RuntimeError("Ambiguous or missing linux/amd64 manifest")
        pinned = SOURCE_REPO + "@" + matches[0]
        manifest = json.loads(raw(pinned, env))
    else:
        pinned = top
    if "layers" not in manifest or "config" not in manifest:
        raise RuntimeError("Source is not a single-platform image")
    cfg = config(pinned, env)
    if cfg.get("os") != "linux" or cfg.get("architecture") != "amd64":
        raise RuntimeError("Source config platform mismatch")
    return pinned, manifest, cfg

def set_uploads(count):
    # Edit only the disposable runner; preserve all existing daemon options.
    path = "/etc/docker/daemon.json"
    script = """import json, pathlib, sys
p = pathlib.Path('/etc/docker/daemon.json')
d = json.loads(p.read_text()) if p.exists() else {}
d['max-concurrent-uploads'] = int(sys.argv[1])
p.write_text(json.dumps(d, indent=2) + '\\n')
"""
    subprocess.run(["sudo", "-n", "python3", "-c", script, str(count)], check=True, timeout=30)
    subprocess.run(["sudo", "-n", "dockerd", "--validate", "--config-file", path], check=True, timeout=30)
    subprocess.run(["sudo", "-n", "systemctl", "restart", "docker"], check=True, timeout=90)
    for attempt in range(15):
        ready = subprocess.run(["docker", "info", "--format", "{{.Driver}}"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        if ready.returncode == 0:
            print(f"Docker ready with configured max-concurrent-uploads={count}", flush=True)
            return
        time.sleep(2)
    raise RuntimeError("Docker daemon did not become ready")

def verify(target, cfg, env):
    content = config(target, env)
    manifest = json.loads(raw(target, env))
    ok = (content.get("architecture") == cfg["architecture"]
          and content.get("os") == cfg["os"]
          and content.get("rootfs", {}).get("diff_ids") == cfg["rootfs"]["diff_ids"]
          and content.get("config") == cfg.get("config"))
    return {"content_matches": ok, "destination_config_digest": manifest.get("config", {}).get("digest"),
            "destination_layers": [x["digest"] for x in manifest.get("layers", [])]}

def report(data):
    output = Path(os.environ["RUNNER_TEMP"]) / "mihomo-benchmark.json"
    output.write_text(json.dumps(data, indent=2) + "\n")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        out.write("## Mihomo V1.1 Alpha benchmark\n\n")
        out.write(f"Source: {data.get('source', 'not resolved')} | Platform: {PLATFORM}\n\n")
        if "source_layer_bytes" in data:
            out.write(f"Source compressed layers: {data['source_layer_bytes']/1024**2:.2f} MiB\n\n")
        out.write("| Method | Test repository | Pull s | Push/copy s | Runner TX MiB (push/copy) | Reuse signals | Verified | Status |\n")
        out.write("|---|---|---:|---:|---:|---|---|---|\n")
        for row in data["results"]:
            transfer = row.get("transfer", {})
            reuse = sum(transfer.get(k,0) for k in ("existing_lines","mounted_lines","skipped_blob_lines"))
            seconds = transfer.get("seconds")
            tx = transfer.get("runner_tx_bytes")
            out.write(f"| {row['method']} | {row['test_repo']} | {row.get('pull',{}).get('seconds','-')} | "
                      f"{seconds if seconds is not None else '-'} | "
                      f"{round(tx/1024**2,2) if tx is not None else '-'} | {reuse} | "
                      f"{row.get('verification',{}).get('content_matches','-')} | {row['status']} |\n")
        if data.get("setup_error"):
            out.write(f"\nSetup failed: {data['setup_error']}\n")
        out.write("\nSeparate test repositories prevent overwriting production, but ACR may deduplicate layers across repositories. "
                  "Runner TX includes unrelated traffic; it is not an exact registry upload byte count. "
                  "Treat cached/mounted results as warm, not cold-transfer comparisons. "
                  "Docker push time excludes pull; Skopeo copy includes source fetch. "
                  "No remote cleanup is attempted; test repositories/tags can be removed manually after review.\n")

def main():
    data = {"source": SOURCE_REPO+"@"+SOURCE_DIGEST, "platform": PLATFORM, "results": []}
    failed = False
    try:
        registry = os.environ["ALIYUN_REGISTRY"].strip()
        namespace = os.environ["ALIYUN_NAME_SPACE"].strip()
        user = os.environ["ALIYUN_REGISTRY_USER"]
        password = os.environ["ALIYUN_REGISTRY_PASSWORD"]
        if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", registry) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", namespace):
            raise RuntimeError("Missing or invalid registry configuration")
        if not user or not password:
            raise RuntimeError("Missing registry credentials")
        run = os.environ["GITHUB_RUN_ID"]
        attempt = os.environ["GITHUB_RUN_ATTEMPT"]
        if not run.isdigit() or not attempt.isdigit():
            raise RuntimeError("Invalid run identity")
        with tempfile.TemporaryDirectory(prefix="mihomo-bench-") as tmp:
            env = dict(os.environ, DOCKER_CONFIG=tmp, REGISTRY_AUTH_FILE=str(Path(tmp)/"auth.json"))
            # Credentials are passed via stdin, never as command arguments or artifact content.
            require(measure(["docker", "login", "--username", user, "--password-stdin", registry],
                            env, timeout=90, password=password), "docker login")
            require(measure(["skopeo", "login", "--username", user, "--password-stdin", registry],
                            env, timeout=90, password=password), "skopeo login")
            pinned, manifest, cfg = pin_source(env)
            data["source"] = pinned
            data["source_layer_bytes"] = sum(x["size"] for x in manifest["layers"])
            data["source_layers"] = [x["digest"] for x in manifest["layers"]]
            print(f"Pinned source: {pinned}; compressed layers: {data['source_layer_bytes']} bytes", flush=True)
            for method, uploads in METHODS:
                repo = "benchmark-mihomo-" + method
                tag = f"run-{run}-{attempt}"
                target = registry + "/" + namespace + "/" + repo + ":" + tag
                row = {"method": method, "test_repo": repo+":"+tag, "status": "failed"}
                data["results"].append(row)
                print(f"\n=== {method}: {repo}:{tag} ===", flush=True)
                stage = "prepare"
                try:
                    if uploads is not None:
                        set_uploads(uploads)
                        stage = "pull"
                        row["pull"] = measure(["docker", "pull", "--platform", PLATFORM, pinned], env, 600)
                        require(row["pull"], stage)
                        stage = "tag"
                        image_id = capture(["docker", "image", "inspect", "--format", "{{.Id}}", pinned], env).decode().strip()
                        require(measure(["docker", "tag", image_id, target], env, 60), stage)
                        stage = "push"
                        row["transfer"] = measure(["docker", "push", "--platform", PLATFORM, target], env)
                    else:
                        stage = "copy"
                        row["transfer"] = measure(["skopeo", "copy", "--preserve-digests",
                                                   "docker://"+pinned, "docker://"+target], env)
                    require(row["transfer"], stage)
                    stage = "verify"
                    row["verification"] = verify(target, cfg, env)
                    if not row["verification"]["content_matches"]:
                        raise RuntimeError("Destination content mismatch")
                    row["status"] = "success"
                except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
                    row["status"] = "failed at " + stage
                    failed = True
                    print(f"Benchmark {method}: failed at {stage}; continue to other methods", flush=True)
                finally:
                    if uploads is not None:
                        # Only remove experiment-local references on this disposable runner.
                        for ref in (target, pinned):
                            try:
                                subprocess.run(["docker", "image", "rm", ref], env=env,
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
                            except (OSError, subprocess.SubprocessError):
                                print("Local reference cleanup incomplete", flush=True)
                    # Persist machine-readable partial results as each method finishes.
                    (Path(os.environ["RUNNER_TEMP"])/"mihomo-benchmark.json").write_text(json.dumps(data, indent=2)+"\n")
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        data["setup_error"] = type(exc).__name__
        print("Benchmark setup failed; see preceding command output", flush=True)
        failed = True
    finally:
        report(data)
    if failed or len(data["results"]) != len(METHODS):
        raise SystemExit(1)

if __name__ == "__main__":
    main()

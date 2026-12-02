"""Beta: isolated Skopeo copies and conservative read-only content matching."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

from mihomo_benchmark import measure, require, raw, config

GIB = 1024**3
CASES = [
    ("python-slim", "docker.io/library/python:3.11-slim", "linux/amd64", 25*60),
    ("homeassistant", "docker.io/homeassistant/home-assistant:latest", "linux/amd64", 60*60),
    ("alist-arm64", "docker.io/xiaoyaliu/alist:latest", "linux/arm64", 25*60),
]
MIHOMO_FIXED = "docker.io/metacubex/mihomo@sha256:faa8b18e340f1bf6313384011bed104b0d18426ebcf10105ef2841de60697b9e"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")

def digest(payload):
    return "sha256:" + hashlib.sha256(payload).hexdigest()

def repo_name(ref):
    name = ref.split("@", 1)[0]
    tail = name.rsplit("/", 1)[-1]
    return name.rsplit(":", 1)[0] if ":" in tail else name

def choose_platform(manifest, platform):
    os_name, arch = platform.split("/")
    items = [x for x in manifest["manifests"]
             if x.get("platform", {}).get("os") == os_name
             and x.get("platform", {}).get("architecture") == arch]
    if arch == "arm64":
        items = [x for x in items if x["platform"].get("variant", "") in ("", "v8")]
    if len(items) != 1 or not DIGEST.fullmatch(items[0].get("digest", "")):
        raise ValueError("Missing or ambiguous platform manifest")
    return items[0]["digest"]

def describe(ref, platform, env, single_only=False):
    payload = raw(ref, env)
    manifest = json.loads(payload)
    if "manifests" in manifest:
        if single_only:
            raise ValueError("Target is a multi-platform index, not a legacy single-platform tag")
        selected = choose_platform(manifest, platform)
    else:
        selected = digest(payload)
    pinned = repo_name(ref) + "@" + selected
    payload = raw(pinned, env)
    if digest(payload) != selected:
        raise ValueError("Manifest bytes do not match the pinned digest")
    manifest = json.loads(payload)
    layers = manifest.get("layers")
    cfg_digest = manifest.get("config", {}).get("digest", "")
    if not isinstance(layers, list) or not DIGEST.fullmatch(cfg_digest):
        raise ValueError("Unsupported manifest format")
    if any(not DIGEST.fullmatch(x.get("digest", "")) or not isinstance(x.get("size"), int)
           or x["size"] < 0 for x in layers):
        raise ValueError("Invalid layer descriptors")
    cfg = config(pinned, env)
    rootfs = cfg.get("rootfs", {})
    diffs = rootfs.get("diff_ids")
    actual = f"{cfg.get('os')}/{cfg.get('architecture')}"
    if actual != platform or (platform == "linux/arm64" and cfg.get("variant", "") not in ("", "v8")):
        raise ValueError("Unexpected image platform")
    if (rootfs.get("type") != "layers" or not isinstance(diffs, list)
            or len(diffs) != len(layers) or any(not DIGEST.fullmatch(x) for x in diffs)):
        raise ValueError("Cannot validate ordered uncompressed layers")
    return {
        "pinned": pinned, "manifest_digest": selected, "config_digest": cfg_digest,
        "platform": actual, "variant": cfg.get("variant", ""), "diff_ids": diffs,
        "layers": [x["digest"] for x in layers], "compressed_bytes": sum(x["size"] for x in layers),
    }

def compare(source, target):
    """Skip only on a verified matching image config, platform and rootfs.
    Manifest formats/compression may differ. Never treat an unknown as equal."""
    if not source or not target:
        return "unknown"
    required = ("manifest_digest", "config_digest", "platform", "variant", "diff_ids", "layers")
    if any(k not in row for row in (source, target) for k in required):
        return "unknown"
    if any(not DIGEST.fullmatch(row.get(key, "")) for row in (source,target)
           for key in ("manifest_digest", "config_digest")):
        return "unknown"
    if any(not isinstance(row["diff_ids"], list) or not isinstance(row["layers"], list)
           or len(row["diff_ids"]) != len(row["layers"]) for row in (source,target)):
        return "unknown"
    if any(source[k] != target[k] for k in ("platform", "variant", "config_digest", "diff_ids")):
        return "different"
    return "same-manifest" if source["manifest_digest"] == target["manifest_digest"] else "same-config-rootfs"

def same(result):
    return result in ("same-manifest", "same-config-rootfs")

def safe_description(row):
    # Keep public source digests, platform and counts. Never include target registry address.
    return {k:v for k,v in row.items() if k != "pinned"}

def check_only(source, target_ref, platform, env):
    start = time.monotonic()
    try:
        target = describe(target_ref, platform, env, single_only=True)
        return {"decision": compare(source, target), "target": safe_description(target),
                "seconds": round(time.monotonic()-start, 3), "transfer_attempted": False}
    except (ValueError, OSError, KeyError, subprocess.SubprocessError):
        return {"decision": "unknown", "seconds": round(time.monotonic()-start,3), "transfer_attempted": False}

def measured_copy(source, target, env, limit):
    initial = shutil.disk_usage("/").free
    temp_initial = shutil.disk_usage(env["TMPDIR"]).free
    if min(initial,temp_initial) < 8*GIB:
        raise RuntimeError("Insufficient disk for test")
    stop = threading.Event()
    minima = [initial,temp_initial]
    def sample():
        while not stop.is_set():
            minima[0] = min(minima[0],shutil.disk_usage("/").free)
            minima[1] = min(minima[1],shutil.disk_usage(env["TMPDIR"]).free)
            stop.wait(0.5)
    sampler = threading.Thread(target=sample,daemon=True)
    sampler.start()
    try:
        result = measure(["skopeo","copy","--preserve-digests","docker://"+source,
                          "docker://"+target],env,timeout=limit)
    finally:
        stop.set()
        sampler.join()
    result.update(root_free_before=initial,root_free_min_sampled=minima[0],
                  tmp_free_before=temp_initial,tmp_free_min_sampled=minima[1])
    return result

def write(data, summary=False):
    path=Path(os.environ["RUNNER_TEMP"])/"skopeo-beta.json"
    path.write_text(json.dumps(data,indent=2)+"\n")
    if not summary:
        return
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
        out.write("## V1.1 Beta isolated Skopeo tests\n\n")
        out.write("| Image | Platform | Compressed MiB | Copy seconds | TX MiB | Sampled disk loss MiB | Verification | Status |\n")
        out.write("|---|---|---:|---:|---:|---:|---|---|\n")
        for row in data["copies"]:
            t=row.get("transfer",{})
            size=row.get("source",{}).get("compressed_bytes")
            tx=t.get("runner_tx_bytes")
            disk=t.get("root_free_before",0)-t.get("root_free_min_sampled",0)
            out.write(f"| {row['image']} | {row['platform']} | {round(size/1024**2,2) if size is not None else '-'} | "
                      f"{t.get('seconds','-')} | {round(tx/1024**2,2) if tx is not None else '-'} | "
                      f"{round(disk/1024**2,2) if t else '-'} | {row.get('verification',{}).get('decision','-')} | {row['status']} |\n")
        out.write("\n### Read-only digest checks\n\n")
        for row in data["checks"]:
            out.write(f"- {row['name']}: {row.get('decision','unknown')} ({row.get('seconds','-')} s); transfer attempted: false\n")
        if data.get("setup_error"):
            out.write(f"\nSetup error: {data['setup_error']}\n")
        out.write("\nCopy targets are isolated beta test repositories, not production. Registry deduplication may affect time and traffic. "
                  "TX is whole-runner traffic; disk loss is sampled, not an exact peak. "
                  "The skip check compares manifest/config/rootfs metadata; it does not prove every blob is retrievable. "
                  "No remote deletes are performed.\n")

def main():
    data={"copies":[],"checks":[]}
    failed=False
    source_records={}
    try:
        registry=os.environ["ALIYUN_REGISTRY"].strip()
        namespace=os.environ["ALIYUN_NAME_SPACE"].strip()
        user=os.environ["ALIYUN_REGISTRY_USER"]
        password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
        if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?",registry) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*",namespace) or not user or not password:
            raise RuntimeError("Invalid registry configuration")
        run=os.environ["GITHUB_RUN_ID"]
        attempt=os.environ["GITHUB_RUN_ATTEMPT"]
        if not run.isdigit() or not attempt.isdigit():
            raise RuntimeError("Invalid run identity")
        with tempfile.TemporaryDirectory(prefix="skopeo-beta-") as temp:
            env=dict(os.environ,REGISTRY_AUTH_FILE=str(Path(temp)/"auth.json"),TMPDIR=temp,DOCKER_CONFIG=temp)
            require(measure(["skopeo","login","--username",user,"--password-stdin",registry],env,90,password),"login")
            prefix=registry+"/"+namespace+"/"
            # Never write to this production target.
            try:
                start=time.monotonic()
                fixed=describe(MIHOMO_FIXED,"linux/amd64",env)
                existing=check_only(fixed,prefix+"mihomo:latest","linux/amd64",env)
                data["checks"].append({"name":"Production Mihomo vs #70 pinned source",**existing})
                print("Read-only Mihomo fixed comparison: "+existing["decision"],flush=True)
                current=describe("docker.io/metacubex/mihomo:latest","linux/amd64",env)
                current_result=check_only(current,prefix+"mihomo:latest","linux/amd64",env)
                data["checks"].append({"name":"Production Mihomo vs current upstream latest",**current_result})
                print("Read-only Mihomo latest comparison: "+current_result["decision"],flush=True)
                if existing["decision"]=="unknown" or current_result["decision"]=="unknown":
                    failed=True
            except (ValueError,OSError,KeyError,subprocess.SubprocessError):
                data["checks"].append({"name":"Production Mihomo","decision":"unknown","transfer_attempted":False})
                failed=True
            write(data)
            for key,ref,platform,limit in CASES:
                target_name=f"benchmark-beta-{key}:run-{run}-{attempt}"
                target=prefix+target_name
                row={"image":ref,"platform":platform,"target":target_name,"status":"failed"}
                data["copies"].append(row)
                stage="resolve"
                print(f"\n=== {key} {platform} ===",flush=True)
                try:
                    source=describe(ref,platform,env)
                    source_records[key]=source
                    row["source"]=safe_description(source)
                    row["pinned_source"]=source["pinned"]
                    print(f"Pinned {source['pinned']}, {source['compressed_bytes']} compressed bytes",flush=True)
                    stage="copy"
                    row["transfer"]=measured_copy(source["pinned"],target,env,limit)
                    require(row["transfer"],stage)
                    stage="verify"
                    row["verification"]=check_only(source,target,platform,env)
                    if not same(row["verification"]["decision"]):
                        raise RuntimeError("Destination metadata not equivalent")
                    # A fresh read proves the preflight would skip an unchanged target;
                    # the check deliberately does not issue any copy command.
                    row["second_preflight"]=check_only(source,target,platform,env)
                    data["checks"].append({"name":key+" unchanged test target",**row["second_preflight"]})
                    if not same(row["second_preflight"]["decision"]):
                        raise RuntimeError("Repeated metadata check not equivalent")
                    row["status"]="success"
                    print(f"Verified {key}: {row['verification']['decision']}; repeat preflight skips",flush=True)
                except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError):
                    row["status"]="failed at "+stage
                    failed=True
                    print(f"{key}: failed at {stage}; continuing",flush=True)
                finally:
                    write(data)
            if "python-slim" in source_records:
                negative=check_only(source_records["python-slim"],prefix+"mihomo:latest","linux/amd64",env)
                data["checks"].append({"name":"Negative control: Python vs production Mihomo",**negative})
                if negative["decision"]!="different":
                    failed=True
    except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        data["setup_error"]=type(exc).__name__
        failed=True
        print("Beta setup failed; review prior output",flush=True)
    finally:
        write(data,summary=True)
        # Small public-safe report in job logs, independently readable from Actions API.
        print("BETA_RESULT="+json.dumps(data,separators=(",",":")),flush=True)
    if failed or len(data["copies"])!=len(CASES):
        raise SystemExit(1)

if __name__=="__main__":
    main()

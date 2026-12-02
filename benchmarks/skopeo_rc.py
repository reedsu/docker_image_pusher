"""RC isolated experiment: fixed large image, newer Skopeo, format, Docker fallback."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from mihomo_benchmark import measure, require, capture, tx_bytes, raw
from skopeo_beta import describe, check_only, same, safe_description

SOURCE = "docker.io/homeassistant/home-assistant@sha256:fbbd521bd989893b6c350877d17e1eb1126b6a1bfb715c28e6945f1c82ae0093"
PLATFORM = "linux/amd64"
NEW_IMAGE = "quay.io/skopeo/stable:v1.22.3"
COPY_LIMIT = 25*60
GIB = 1024**3

def classify(code, message):
    if code == 0:
        return "success"
    # Ignore SHA identifiers and progress lines: a hex digest may contain 429/503.
    lines = [re.sub(r"\bsha256:[a-f0-9]{64}\b", "", x.lower())
             for x in message.splitlines()
             if not re.search(r"copying blob|pulling fs layer|download complete|pull complete|: preparing$|: waiting$|: pushed$", x.lower())]
    low = "\n".join(lines)
    if any(x in low for x in ("unauthorized", "authentication required", "denied", "no space left", "insufficient disk")):
        return "global"
    if code == 124:
        return "transient"
    if any(x in low for x in ("blob type invalid", "unsupported media type", "manifest invalid", "unsupported manifest", "manifest format", "manifest type not supported", "compression format not supported")):
        return "compatibility"
    if any(x in low for x in ("timeout", "timed out", "connection reset", "too many requests", "unexpected eof", "connection refused", "temporary failure", "tls handshake timeout")) or re.search(r"\b(?:http(?:/\d(?:\.\d)?)?\s+|(?:status(?: code)?|response(?: status)?)\s*[:=]?\s*)(?:429|502|503|504)\b|\b(?:429 too many requests|502 bad gateway|503 service unavailable|504 gateway timeout)\b",low):
        return "transient"
    return "unknown"

def fallback_allowed(code, message):
    return classify(code,message) == "compatibility"

def transfer(args, env, limit):
    start=time.monotonic()
    tx=tx_bytes()
    before=shutil.disk_usage("/").free
    if before < 8*GIB:
        raise RuntimeError("Insufficient disk")
    minimum=[before]
    stop=threading.Event()
    def sample():
        while not stop.is_set():
            minimum[0]=min(minimum[0],shutil.disk_usage("/").free)
            stop.wait(0.5)
    sampler=threading.Thread(target=sample,daemon=True)
    # Keep only tail, never print command arguments or credentials.
    tail=[]
    proc=subprocess.Popen(args,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT,text=True,errors="replace",bufsize=1,start_new_session=True)
    def drain():
        for line in proc.stdout:
            for key in ("ALIYUN_REGISTRY_PASSWORD","ALIYUN_REGISTRY_USER","ALIYUN_REGISTRY","ALIYUN_NAME_SPACE"):
                secret=env.get(key,"")
                if secret:
                    line=line.replace(secret,"***")
            print(line.rstrip(),flush=True)
            tail.append(line.rstrip())
            if len(tail)>30:
                tail.pop(0)
    reader=threading.Thread(target=drain,daemon=True)
    reader.start()
    sampler.start()
    try:
        code=proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid,signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid,signal.SIGKILL)
            proc.wait()
        code=124
    finally:
        reader.join(timeout=10)
        stop.set()
        sampler.join()
    reason=classify(code,"\n".join(tail))
    errors=[x for x in tail if any(y in x.lower() for y in ("fatal","error","invalid","denied","failed","timeout"))]
    return {"exit_code":code,"classification":reason,"seconds":round(time.monotonic()-start,3),
            "runner_tx_bytes":max(0,tx_bytes()-tx),"root_free_before":before,"root_free_min_sampled":minimum[0],
            "error_tail":errors[-3:] if code else []}

def write(data, final=False):
    path=Path(os.environ["RUNNER_TEMP"])/"skopeo-rc.json"
    path.write_text(json.dumps(data,indent=2)+"\n")
    if not final:
        return
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
        out.write("## Home Assistant RC compatibility tests\n\n")
        out.write("| Method | Status | Transfer seconds | Error category | Verification |\n|---|---|---:|---|---|\n")
        for r in data["cases"]:
            x=r.get("transfer",{})
            out.write(f"| {r['method']} | {r['status']} | {x.get('seconds','-')} | {x.get('classification','-')} | {r.get('verification',{}).get('decision','-')} |\n")
        out.write(f"\nFallback trigger: {data.get('fallback_trigger','not evaluated')}\n")
        out.write("\nSeparate test tags, no production writes; reuse may affect timings. "
                  "Verification uses remote manifest/config/rootfs metadata, not a full blob download. "
                  "Simulated compatibility failures are marked explicitly. No remote deletes.\n")
    print("RC_RESULT="+json.dumps(data,separators=(",",":")),flush=True)

def main():
    data={"source":SOURCE,"cases":[]}
    fallback_pass=False
    try:
        registry=os.environ["ALIYUN_REGISTRY"].strip()
        namespace=os.environ["ALIYUN_NAME_SPACE"].strip()
        user=os.environ["ALIYUN_REGISTRY_USER"]
        password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
        if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?",registry) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*",namespace) or not user or not password:
            raise RuntimeError("Invalid registry settings")
        run=os.environ["GITHUB_RUN_ID"]
        attempt=os.environ["GITHUB_RUN_ATTEMPT"]
        if not run.isdigit() or not attempt.isdigit():
            raise RuntimeError("Invalid run identity")
        prefix=registry+"/"+namespace+"/"
        tag=f"run-{run}-{attempt}"
        with tempfile.TemporaryDirectory(prefix="skopeo-rc-") as tmp:
            auth=str(Path(tmp)/"auth.json")
            env=dict(os.environ,DOCKER_CONFIG=tmp,REGISTRY_AUTH_FILE=auth,TMPDIR=tmp)
            require(measure(["skopeo","login","--username",user,"--password-stdin",registry],env,90,password),"skopeo login")
            require(measure(["docker","login","--username",user,"--password-stdin",registry],env,90,password),"docker login")
            source=describe(SOURCE,PLATFORM,env)
            data["source_meta"]=safe_description(source)
            original=json.loads(raw(SOURCE,env))
            data["source_media_type"]=original.get("mediaType")
            data["source_layer_types"]=sorted(set(x.get("mediaType","unknown") for x in original["layers"]))
            data["system_skopeo"]=capture(["skopeo","--version"],env).decode().strip()
            print(f"Fixed source: {SOURCE}, {source['compressed_bytes']} compressed bytes; media types: {data['source_layer_types']}",flush=True)
            # Each case uses a dedicated repository; a fresh tag alone would not prevent reuse.
            def skopeo_case(method, command, flags):
                relative="benchmark-rc-"+method+":"+tag
                target=prefix+relative
                row={"method":method,"target":relative,"status":"failed"}
                data["cases"].append(row)
                try:
                    print("\n=== "+method+" ===",flush=True)
                    row["transfer"]=transfer(command+["copy"]+flags+["docker://"+SOURCE,"docker://"+target],env,COPY_LIMIT)
                    if row["transfer"]["exit_code"]==0:
                        row["verification"]=check_only(source,target,PLATFORM,env)
                        row["status"]="success" if same(row["verification"]["decision"]) else "verification-failed"
                except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
                    row["status"]="setup-or-execution-error"
                    row["error_type"]=type(exc).__name__
                finally:
                    write(data)
                return row,target

            old,old_target=skopeo_case("system",["skopeo"],["--preserve-digests"])
            # Use a fixed release tag, capture actual image ID/digest, no daemon socket in tool container.
            newer=None
            container_name="skopeo-rc-"+run+"-"+attempt
            try:
                install=measure(["docker","pull","--platform",PLATFORM,NEW_IMAGE],env,600)
                data["new_tool_pull"]=install
                require(install,"new Skopeo tool pull")
                ident=capture(["docker","image","inspect","--format","{{.Id}}",NEW_IMAGE],env).decode().strip()
                data["new_tool_image_id"]=ident
                data["new_tool_repo_digests"]=json.loads(capture(["docker","image","inspect","--format","{{json .RepoDigests}}",NEW_IMAGE],env))
                version_cmd=["docker","run","--rm","--network","host","--entrypoint","skopeo",ident,"--version"]
                data["new_tool_version"]=capture(version_cmd,env).decode().strip()
                cmd=["docker","run","--rm","--name",container_name,"--network","host",
                     "-v",auth+":/auth.json:ro","--entrypoint","skopeo",ident]
                newer,_=skopeo_case("new",cmd,["--authfile","/auth.json","--preserve-digests"])
            except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
                data["cases"].append({"method":"new","status":"tool-setup-failed","error_type":type(exc).__name__})
            finally:
                subprocess.run(["docker","rm","-f",container_name],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30)
                write(data)
            # Changing manifest format may change digest; verify content equivalence instead.
            converted,_=skopeo_case("v2s2",["skopeo"],["--format","v2s2"])
            # Drive the SAME routing function with a real compatibility failure if available.
            # If none, exercise it with a clearly labelled synthetic failure, not a fabricated server response.
            observed=old.get("transfer",{})
            message="\n".join(observed.get("error_tail",[]))
            if fallback_allowed(observed.get("exit_code",0),message):
                trigger_code=observed["exit_code"]
                trigger_message=message
                fallback_target=old_target
                relative=old["target"]
                data["fallback_trigger"]="actual-system-compatibility-failure"
            else:
                trigger_code=1
                trigger_message="synthetic test: blob type invalid"
                fallback_target=prefix+"benchmark-rc-fallback:"+tag
                relative="benchmark-rc-fallback:"+tag
                data["fallback_trigger"]="synthetic-compatibility-failure"
            row={"method":"docker-fallback","target":relative,"status":"failed"}
            data["cases"].append(row)
            stage="route"
            try:
                if not fallback_allowed(trigger_code,trigger_message):
                    raise RuntimeError("Compatibility routing rejected")
                print("\n=== Docker fallback ("+data["fallback_trigger"]+") ===",flush=True)
                if shutil.disk_usage("/").free < 8*GIB:
                    raise RuntimeError("Insufficient disk for Docker fallback")
                stage="pull"
                row["pull"]=transfer(["docker","pull","--platform",PLATFORM,SOURCE],env,15*60)
                require(row["pull"],stage)
                stage="tag"
                image_id=capture(["docker","image","inspect","--format","{{.Id}}",SOURCE],env).decode().strip()
                require(measure(["docker","tag",image_id,fallback_target],env,60),stage)
                stage="push"
                row["transfer"]=transfer(["docker","push","--platform",PLATFORM,fallback_target],env,35*60)
                require(row["transfer"],stage)
                stage="verify"
                row["verification"]=check_only(source,fallback_target,PLATFORM,env)
                if not same(row["verification"]["decision"]):
                    raise RuntimeError("Docker fallback metadata not equivalent")
                row["status"]="success"
                fallback_pass=True
            except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
                row["status"]="failed-at-"+stage
                row["error_type"]=type(exc).__name__
            finally:
                for ref in (fallback_target,SOURCE):
                    subprocess.run(["docker","image","rm",ref],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=60)
                write(data)
    except (RuntimeError,OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        data["setup_error"]=type(exc).__name__
        print("RC setup or cleanup error; see preceding output",flush=True)
    finally:
        data["fallback_pass"]=fallback_pass
        write(data,final=True)
    # A compatibility failure in exploratory methods is expected; fallback must actually pass.
    if not fallback_pass or data.get("setup_error"):
        raise SystemExit(1)

if __name__=="__main__":
    main()

"""Real registry smoke test, isolated targets only."""
import os
from pathlib import Path
import tempfile
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from sync_hybrid import Hybrid,equivalent
from sync_images import logged,disk_check
from plan_sync import mappings,destination_id

def main():
    destination_id()
    registry=os.environ["ALIYUN_REGISTRY"].strip()
    ns=os.environ["ALIYUN_NAME_SPACE"].strip()
    user=os.environ["ALIYUN_REGISTRY_USER"]
    password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
    run=os.environ["GITHUB_RUN_ID"]
    attempt=os.environ["GITHUB_RUN_ATTEMPT"]
    if not run.isdigit() or not attempt.isdigit():
        raise ValueError("Invalid test run identity")
    disk_check()
    with tempfile.TemporaryDirectory(prefix="v11-smoke-") as tmp:
        h=Hybrid(registry,ns,str(Path(tmp)/"auth.json"),600,900)
        h.login(user,password)
        logged(["docker","login","--username",user,"--password-stdin",registry],"login",60,password)
        try:
            _,src=h.inspect("docker.io/metacubex/mihomo:latest","linux/amd64")
            current=h.target_meta(registry+"/"+ns+"/mihomo:latest","linux/amd64")
            print("Production Mihomo read-only comparison:", "same" if equivalent(src,current) else "different-or-unknown",flush=True)
            for idx,row in enumerate(mappings("python:3.11-slim\n--platform=linux/arm64 xiaoyaliu/alist")):
                row=dict(row,target=f"benchmark-v11-smoke-{idx}:run-{run}-{attempt}")
                state,reason=h.copy(row)
                print(f"SMOKE {idx} first: {state} {reason}",flush=True)
                if state!="success":
                    raise RuntimeError("Fresh isolated tag was not copied")
                state,reason=h.copy(row)
                print(f"SMOKE {idx} repeat: {state} {reason}",flush=True)
                if state!="skipped":
                    raise RuntimeError("Unchanged isolated tag did not skip")
        finally:
            logged(["docker","logout",registry],"logout",30)

if __name__=="__main__":main()

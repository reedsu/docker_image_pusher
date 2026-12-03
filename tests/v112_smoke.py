"""Isolated Docker recompression proof: first copy, then new instance reuses proof."""
import os,sys,tempfile,json,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from sync_hybrid import Hybrid,route
from sync_images import login_registry,logged
from plan_sync import destination_id,proof_valid
def main():
    destination_id()
    registry=os.environ["ALIYUN_REGISTRY"].strip()
    ns=os.environ["ALIYUN_NAME_SPACE"].strip()
    user=os.environ["ALIYUN_REGISTRY_USER"];password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
    run=os.environ["GITHUB_RUN_ID"];attempt=os.environ["GITHUB_RUN_ATTEMPT"]
    if not run.isdigit() or not attempt.isdigit(): raise ValueError("Invalid run identity")
    row={"source":"docker.io/homeassistant/home-assistant@sha256:fbbd521bd989893b6c350877d17e1eb1126b6a1bfb715c28e6945f1c82ae0093",
         "platform":"linux/amd64","target":f"benchmark-v112-zstd:run-{run}-{attempt}"}
    with tempfile.TemporaryDirectory() as tmp:
        auth=str(Path(tmp)/"auth.json")
        login_registry(registry,user,password)
        h=Hybrid(registry,ns,auth,300,600);h.login(user,password)
        try:
            _,src=h.inspect(row["source"],row["platform"])
            if route(src)!="docker": raise RuntimeError("Expected Docker route")
            start=time.monotonic();state,reason=h.copy(row)
            proof=h.last_proof
            print("V112_FIRST="+json.dumps({"state":state,"reason":reason,"seconds":round(time.monotonic()-start,2),"proof":proof}),flush=True)
            if state!="success" or not proof_valid(proof): raise RuntimeError("No verified transfer proof")
            # Serialize and reload, using a fresh engine instance.
            proof=json.loads(json.dumps(proof))
            second=Hybrid(registry,ns,auth,300,600);second.proofs={row["target"]:proof}
            start=time.monotonic();state,reason=second.copy(row)
            print("V112_REPEAT="+json.dumps({"state":state,"reason":reason,"seconds":round(time.monotonic()-start,2)}),flush=True)
            if state!="skipped" or "prior Docker transfer proof" not in reason: raise RuntimeError("Proof skip not exercised")
        finally:
            logged(["docker","logout",registry],"logout",30)
if __name__=="__main__":main()

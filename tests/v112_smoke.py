"""Cross-job validation with real tiny Zstd source and isolated ACR destination."""
import os,sys,tempfile,json,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from sync_hybrid import Hybrid,route,skip_equivalent,proof_matches
from sync_images import login_registry,logged
from plan_sync import destination_id,proof_valid,validate_results

def main():
    stage=sys.argv[1]; root=Path(sys.argv[2])
    registry=os.environ["ALIYUN_REGISTRY"].strip();ns=os.environ["ALIYUN_NAME_SPACE"].strip()
    user=os.environ["ALIYUN_REGISTRY_USER"];password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
    run=os.environ["GITHUB_RUN_ID"];attempt=os.environ["GITHUB_RUN_ATTEMPT"]
    if not run.isdigit() or not attempt.isdigit(): raise ValueError("Invalid run identity")
    row={"source":"localhost:5000/v112-fixture:latest","platform":"linux/amd64",
         "target":f"benchmark-v112-tiny-zstd:run-{run}-{attempt}"}
    plan={"sha":os.environ["GITHUB_SHA"],"run_id":run,"attempt":attempt,"mode":"selected",
          "repository":os.environ["GITHUB_REPOSITORY"],"destination":destination_id(),"pending":[row]}
    with tempfile.TemporaryDirectory() as tmp:
        auth=str(Path(tmp)/"auth.json")
        login_registry(registry,user,password)
        h=Hybrid(registry,ns,auth,120,180);h.login(user,password)
        try:
            _,src=h.inspect(row["source"],row["platform"])
            if route(src)!="docker": raise RuntimeError("Expected Zstd Docker route")
            if stage=="repeat":
                saved=json.loads((root/"sync-results.json").read_text())
                report=validate_results(saved,plan)
                proof=report["results"][0]["proof"]
                if not proof_valid(proof): raise RuntimeError("Invalid downloaded proof")
                h.proofs={row["target"]:proof}
                dest=h.target_meta(registry+"/"+ns+"/"+row["target"],row["platform"])
                if skip_equivalent(src,dest) or not proof_matches(proof,src,dest):
                    raise RuntimeError("Fixture did not exercise recompression proof")
                invalid="sha256:"+"0"*64
                if proof_matches(dict(proof,source_manifest=invalid),src,dest) or proof_matches(dict(proof,target_manifest=invalid),src,dest):
                    raise RuntimeError("Changed digest accepted")
            start=time.monotonic();state,reason=h.copy(row)
            result={"state":state,"reason":reason,"seconds":round(time.monotonic()-start,2),"proof":h.last_proof}
            print("V112_"+stage.upper()+"="+json.dumps(result),flush=True)
            if stage=="first":
                if state!="success" or not proof_valid(h.last_proof): raise RuntimeError("No verified transfer proof")
                report={"schema":2,**{k:v for k,v in plan.items() if k!="pending"},"engine":"auto","finished":True,"results":[{**row,**result}]}
                validate_results(report,plan)
                (root/"sync-results.json").write_text(json.dumps(report,indent=2))
            elif state!="skipped" or "prior Docker transfer proof" not in reason:
                raise RuntimeError("Proof skip not exercised")
        finally:
            logged(["docker","logout",registry],"logout",30)
if __name__=="__main__":main()

"""Isolated actual FFmpeg transfer and small-image control; no production writes."""
import os,json,time,sys,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from sync_hybrid import Hybrid,route
from sync_images import login_registry,logged,CommandError,GlobalError,classify,disk_check
from plan_sync import destination_id

def main():
    destination_id()
    registry=os.environ["ALIYUN_REGISTRY"].strip()
    ns=os.environ["ALIYUN_NAME_SPACE"].strip()
    user=os.environ["ALIYUN_REGISTRY_USER"]
    password=os.environ["ALIYUN_REGISTRY_PASSWORD"]
    run=os.environ["GITHUB_RUN_ID"];attempt=os.environ["GITHUB_RUN_ATTEMPT"]
    if not run.isdigit() or not attempt.isdigit(): raise ValueError("invalid identity")
    disk_check()
    results=[]
    report=Path(os.environ["RUNNER_TEMP"])/"v111-ffmpeg.json"
    with tempfile.TemporaryDirectory() as tmp:
        h=Hybrid(registry,ns,str(Path(tmp)/"auth.json"),180,300)
        login_registry(registry,user,password);h.login(user,password)
        try:
            for name,source in [("ffmpeg","linuxserver/ffmpeg:latest"),("control","python:3.11-slim")]:
                row={"source":source,"platform":"","target":f"benchmark-v111-{name}:run-{run}-{attempt}"}
                start=time.monotonic()
                try:
                    state,reason=h.copy(row)
                except CommandError as e:
                    state,reason="failed",f"{e.stage} exit {e.code} ({classify(e)})"
                except GlobalError:
                    state,reason="global_failure","storage/daemon/auth"
                results.append({"name":name,"state":state,"reason":reason,"seconds":round(time.monotonic()-start,2)})
                print("V111_RESULT="+json.dumps(results[-1]),flush=True)
                report.write_text(json.dumps(results,indent=2))
                if state=="global_failure": break
        finally:
            logged(["docker","logout",registry],"logout",30)
    if len(results)!=2 or any(x["state"]!="success" for x in results): raise SystemExit(1)

if __name__=="__main__": main()

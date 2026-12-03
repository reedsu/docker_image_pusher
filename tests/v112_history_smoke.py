"""Read actual main history without performing registry operations."""
import os,sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import plan_sync as p

identity={"repository":os.environ["GITHUB_REPOSITORY"],"sha":os.environ["GITHUB_SHA"],
          "run_id":os.environ["GITHUB_RUN_ID"],"attempt":os.environ["GITHUB_RUN_ATTEMPT"],
          "destination":p.destination_id()}
repo=identity["repository"]
runs=p.completed_runs(repo,identity)
cancel=next((r for r in runs if r["id"]==47007966933),None)
if cancel is None or not p.prewrite_cancelled(repo,cancel): raise RuntimeError("Cannot prove #77 pre-write cancellation")
baseline,dirty=p.history(repo,identity)
rows=p.mappings(Path("images.txt").read_text())
pending=p.incremental(rows,baseline,dirty)
print("V112_HISTORY="+json.dumps({"baseline_found":baseline is not None,"dirty":sorted(dirty),"pending":pending}),flush=True)
# The acceptance history is fixed to #76/#77/#78; fail safely if newer production runs exist.
if not runs or runs[0]["id"]!=47008113745: raise RuntimeError("Production history changed; reassess expectation")
if baseline is None or len(pending)!=1 or pending[0]["source"]!="homeassistant/home-assistant:latest":
    raise RuntimeError("Expected only Home Assistant compensation")

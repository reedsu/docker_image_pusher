import sys
from pathlib import Path
import unittest
from unittest.mock import patch,Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import plan_sync as p
from sync_hybrid import Hybrid,proof_matches,GZIP,ZSTD
from sync_images import CommandError

def d(x): return "sha256:"+x*64
def meta(manifest,layer,kind):
    return {"manifest":d(manifest),"config":d("c"),"platform":"linux/amd64","diff_ids":[d("d")],
            "layers":[d(layer)],"types":[kind],"sizes":[123],"supported":True}
SRC=meta("a","b",next(iter(ZSTD)))
DST=meta("e","f",next(iter(GZIP)))
PROOF={"kind":"docker-push-v1","source_manifest":d("a"),"target_manifest":d("e"),"config":d("c")}

class Proof(unittest.TestCase):
    def setUp(self):
        self.h=Hybrid("registry.example","test","/tmp/auth",60,60)
        self.row={"source":"homeassistant/home-assistant:latest","platform":"","target":"home-assistant:latest"}
        self.h.inspect=Mock(return_value=("docker.io/homeassistant/home-assistant@"+d("a"),SRC))
    def test_pair(self):
        self.assertTrue(proof_matches(PROOF,SRC,DST))
        self.assertFalse(proof_matches(PROOF,dict(SRC,manifest=d("f")),DST))
        self.assertFalse(proof_matches(PROOF,SRC,dict(DST,manifest=d("a"))))
        self.assertFalse(proof_matches(PROOF,SRC,None))
        self.assertFalse(proof_matches({},SRC,DST))
    def test_record_only_matching_push(self):
        self.h.target_meta=Mock(side_effect=[DST,DST])
        with patch("sync_images.disk_check"),patch("sync_images.copy_one",return_value=d("e")):
            self.assertEqual(self.h.copy(self.row)[0],"success")
        self.assertEqual(self.h.last_proof,PROOF)
        self.h.target_meta=Mock(side_effect=[DST,DST])
        with patch("sync_images.disk_check"),patch("sync_images.copy_one",return_value=d("f")):
            self.h.copy(self.row)
        self.assertIsNone(self.h.last_proof)
    def test_skip_proven_pair(self):
        self.h.proofs={self.row["target"]:PROOF}
        self.h.target_meta=Mock(return_value=DST)
        with patch("sync_images.copy_one") as copy,patch("sync_images.logged") as log:
            self.assertEqual(self.h.copy(self.row)[0],"skipped")
            copy.assert_not_called();log.assert_not_called()
        self.assertEqual(self.h.last_proof,PROOF)

class History(unittest.TestCase):
    def setUp(self):
        self.rows=p.normalized(p.mappings("nginx\nalpine"))
        self.identity={"sha":"a"*40,"repository":"o/r","destination":"dest","run_id":"9","attempt":"1"}
        self.runs=[{"id":8,"run_attempt":1,"conclusion":"failure"},
                   {"id":7,"run_attempt":1,"conclusion":"cancelled"},
                   {"id":6,"run_attempt":1,"conclusion":"success"}]
        self.plan=p.record(self.rows,self.rows,"incremental",dict(self.identity,run_id="8"))
        self.report={"schema":2,"repository":"o/r","destination":"dest","sha":"a"*40,"run_id":"8","attempt":"1",
                    "mode":"incremental","engine":"auto","finished":True,
                    "results":[dict(self.rows[0],state="skipped"),dict(self.rows[1],state="failed")]}
    def test_result_identity(self):
        self.assertEqual(p.validate_results(self.report,self.plan),self.report)
        for bad in [dict(self.report,destination="other"),dict(self.report,finished=False),
                    dict(self.report,results=[self.report["results"][0]]),
                    dict(self.report,results=[self.report["results"][0]]*2)]:
            with self.assertRaises(ValueError): p.validate_results(bad,self.plan)
    def test_targeted_compensation(self):
        with patch("plan_sync.completed_runs",return_value=self.runs),patch("plan_sync.current_mapping",return_value=self.rows),patch("plan_sync.artifact_names",side_effect=[{p.PLAN_PREFIX+"1",p.RESULT_PREFIX+"1"},set(),{p.BASE_PREFIX+"1"}]),patch("plan_sync.load_record",side_effect=[self.plan,{"mapping":self.rows}]),patch("plan_sync.load_results",return_value=self.report),patch("plan_sync.prewrite_cancelled",return_value=True):
            baseline,dirty=p.history("o/r",self.identity)
        self.assertEqual(baseline,self.rows)
        self.assertEqual(dirty,{self.rows[1]["target"]})
    def test_unknown_cancel_is_full(self):
        with patch("plan_sync.completed_runs",return_value=self.runs[1:]),patch("plan_sync.current_mapping",return_value=self.rows),patch("plan_sync.artifact_names",return_value=set()),patch("plan_sync.prewrite_cancelled",return_value=False):
            self.assertEqual(p.history("o/r",self.identity),(None,set()))
    def test_cancel_zero_steps(self):
        run={"id":7,"run_attempt":1,"conclusion":"cancelled","head_sha":"a"*40}
        workflow="    needs: test\nname: Pull\nname: Validate sync logic\nname: Persist attempted plan before any registry writes\nrun: python3 scripts/sync_images.py\n"
        build={"name":"Pull","status":"completed","conclusion":"cancelled","started_at":"timestamp","steps":[]}
        jobs={"total_count":2,"jobs":[{"name":"Validate sync logic","status":"completed","conclusion":"cancelled"},build]}
        with patch("plan_sync.command",return_value=workflow),patch("plan_sync.api",return_value=jobs):
            self.assertTrue(p.prewrite_cancelled("o/r",run))
            build["steps"]=[{"name":"write"}]
            self.assertFalse(p.prewrite_cancelled("o/r",run))
            build["steps"]=[]
            self.assertFalse(p.prewrite_cancelled("o/r",dict(run,run_attempt=2)))

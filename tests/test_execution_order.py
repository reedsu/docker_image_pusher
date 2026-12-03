"""Regression tests for actual execution order vs mutable metadata timestamps."""
import sys
from pathlib import Path
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import plan_sync as p

def run(id,created,updated,attempt=1):
    return {"id":id,"created_at":created,"updated_at":updated,"run_attempt":attempt,
            "status":"completed","conclusion":"success","event":"workflow_dispatch","head_branch":"main"}

class ExecutionOrder(unittest.TestCase):
    def test_old_metadata_update_does_not_reorder(self):
        rows=[run(78,"2026-12-03T01:01:52Z","2026-12-03T01:38:45Z"),
              run(36,"2026-05-08T05:41:47Z","2026-12-03T01:09:34Z"),
              run(77,"2026-12-03T01:00:50Z","2026-12-03T01:01:42Z"),
              run(76,"2026-12-03T00:43:09Z","2026-12-03T00:56:03Z")]
        with patch("plan_sync.api",return_value={"workflow_runs":rows,"total_count":len(rows)}):
            self.assertEqual([r["id"] for r in p.completed_runs("o/r",{"run_id":"999"})],[78,77,76,36])
    def test_real_rerun_is_recent_and_forces_safe_recovery(self):
        rows=[run(76,"2026-12-03T00:43:09Z","2026-12-03T00:56:03Z"),
              run(36,"2026-05-08T05:41:47Z","2026-12-03T01:09:34Z",2)]
        response={"workflow_runs":rows,"total_count":len(rows)}
        jobs={"jobs":[{"name":"Pull","started_at":"2026-12-03T01:05:00Z"}],"total_count":1}
        with patch("plan_sync.api",side_effect=[response,jobs]):
            ordered=p.completed_runs("o/r",{"run_id":"999"})
        self.assertEqual([r["id"] for r in ordered],[36,76])
        with patch("plan_sync.completed_runs",return_value=ordered),patch("plan_sync.current_mapping",return_value=[]),patch("plan_sync.artifact_names") as names:
            self.assertEqual(p.history("o/r",{"run_id":"999","sha":"a"*40}),(None,set()))
            names.assert_not_called()
    def test_unverifiable_rerun_fails_closed(self):
        row=run(36,"2026-05-08T05:41:47Z","2026-12-03T01:09:34Z",2)
        with patch("plan_sync.api",return_value={"jobs":[],"total_count":0}):
            with self.assertRaises(ValueError): p.execution_key("o/r",row)

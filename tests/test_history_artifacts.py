"""Test authenticated archive decoding without registry operations."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import plan_sync as p

class ArtifactRead(unittest.TestCase):
    def setUp(self):
        self.run={"id":123,"head_sha":"a"*40,"run_attempt":1}
        self.identity={"repository":"owner/repo"}
        self.name=p.PLAN_PREFIX+"1"
        self.data={"example":True}
        self.archive=self.zip_bytes("plan.json",json.dumps(self.data))
        self.artifact={"id":456,"name":self.name,"expired":False,"size_in_bytes":len(self.archive),
                       "digest":"sha256:"+hashlib.sha256(self.archive).hexdigest(),
                       "workflow_run":{"id":123,"head_sha":"a"*40,"head_branch":"main"}}
    @staticmethod
    def zip_bytes(name,data):
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,"w") as z:
            z.writestr(name,data)
        return stream.getvalue()
    def read(self):
        return p.read_artifact(self.run,self.identity,self.name,"plan.json")
    def test_exact_id(self):
        with patch("plan_sync.api",return_value={"artifacts":[self.artifact]}),patch("plan_sync.subprocess.check_output",return_value=self.archive) as download:
            self.assertEqual(self.read(),self.data)
            self.assertEqual(download.call_args.args[0],["gh","api","repos/owner/repo/actions/artifacts/456/zip"])
    def test_bad_digest_no_fallback(self):
        self.artifact["digest"]="sha256:"+"0"*64
        with patch("plan_sync.api",return_value={"artifacts":[self.artifact]}),patch("plan_sync.subprocess.check_output",return_value=self.archive),patch("plan_sync.command") as fallback:
            with self.assertRaisesRegex(ValueError,"digest mismatch"): self.read()
            fallback.assert_not_called()
    def test_ambiguous_artifact(self):
        with patch("plan_sync.api",return_value={"artifacts":[self.artifact,self.artifact]}),patch("plan_sync.subprocess.check_output") as download:
            with self.assertRaisesRegex(ValueError,"ambiguous"): self.read()
            download.assert_not_called()
    def test_unexpected_zip_path(self):
        archive=self.zip_bytes("../plan.json","{}")
        self.artifact.update(size_in_bytes=len(archive),digest="sha256:"+hashlib.sha256(archive).hexdigest())
        with patch("plan_sync.api",return_value={"artifacts":[self.artifact]}),patch("plan_sync.subprocess.check_output",return_value=archive):
            with self.assertRaisesRegex(ValueError,"Unexpected artifact contents"): self.read()
    def test_named_download_fallback(self):
        def write_file(args,timeout):
            Path(args[-1],"plan.json").write_text(json.dumps(self.data))
        with patch("plan_sync.api",return_value={"artifacts":[self.artifact]}),patch("plan_sync.subprocess.check_output",side_effect=subprocess.CalledProcessError(1,"gh")),patch("plan_sync.command",side_effect=write_file):
            self.assertEqual(self.read(),self.data)

if __name__=="__main__": unittest.main()

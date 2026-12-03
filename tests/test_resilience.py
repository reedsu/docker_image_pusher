"""Regression tests with actual CLI execution and no real registry writes."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

SCRIPTS=Path(__file__).resolve().parents[1]/"scripts"
sys.path.insert(0,str(SCRIPTS))
import sync_images as sync

def sha(data):
    return "sha256:"+hashlib.sha256(data).hexdigest()

class Budget(unittest.TestCase):
    def test_timeout_consumes_budget(self):
        op=Mock(side_effect=sync.CommandError("skopeo-copy",124,""))
        with patch("sync_images.time.monotonic",side_effect=[0,0,30]),patch("sync_images.time.sleep") as sleep:
            with self.assertRaises(sync.CommandError): sync.retry_budgeted(op,"skopeo-copy",30)
        op.assert_called_once_with(30)
        sleep.assert_not_called()
    def test_early_error_retries_with_remaining_time(self):
        op=Mock(side_effect=[sync.CommandError("push",1,"connection reset"),"ok"])
        with patch("sync_images.time.monotonic",side_effect=[0,0,2,12]),patch("sync_images.time.sleep") as sleep:
            self.assertEqual(sync.retry_budgeted(op,"push",30),"ok")
        self.assertEqual([c.args[0] for c in op.call_args_list],[30,18])
        sleep.assert_called_once_with(10)

class CLI(unittest.TestCase):
    def run_cli(self,mode):
        # Fake only subprocess executables, not Hybrid or the main loop.
        cfg=json.dumps({"architecture":"amd64","os":"linux","rootfs":{"type":"layers","diff_ids":["sha256:"+"a"*64]}}).encode()
        manifest=json.dumps({"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json",
            "config":{"mediaType":"application/vnd.oci.image.config.v1+json","digest":sha(cfg),"size":len(cfg)},
            "layers":[{"mediaType":"application/vnd.oci.image.layer.v1.tar+gzip","digest":"sha256:"+"b"*64,"size":42}]}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            plan=root/"image-sync-plan";plan.mkdir()
            rows=[{"source":"first:latest","platform":"","target":"first:latest"},{"source":"second:latest","platform":"","target":"second:latest"}]
            (plan/"plan.json").write_text(json.dumps({"sha":"a"*40,"run_id":"1","attempt":"1","mode":"selected","destination":hashlib.sha256(b"registry.example/test").hexdigest(),"pending":rows}))
            (root/"cfg").write_bytes(cfg);(root/"manifest").write_bytes(manifest)
            fake=root/"fake";fake.mkdir()
            fake_code=r"""#!/usr/bin/env python3
import os,sys
from pathlib import Path
root=Path(os.environ["FAKE_ROOT"])
name=Path(sys.argv[0]).name
args=sys.argv[1:]
if name=="sudo":
    print("Available\n999999999999");sys.exit(0)
if name=="docker":
    if args[0]=="info": print("/var/lib/docker")
    sys.exit(0)
if args[0]=="login": sys.stdin.read();sys.exit(0)
if args[0]=="inspect":
    ref=args[-1]
    if ref.startswith("docker://registry.example/test/first"): sys.exit(1)
    if ref.startswith("docker://registry.example/test/second"):
        if not (root/"second_copied").exists(): sys.exit(1)
    sys.stdout.buffer.write((root/("cfg" if "--config" in args else "manifest")).read_bytes())
    sys.exit(0)
if args[0]=="copy":
    if "first:latest" in args[-1]:
        if os.environ["FAKE_MODE"]=="global":
            print("unauthorized");sys.exit(1)
        print("timeout");sys.exit(124)
    (root/"second_copied").touch();sys.exit(0)
sys.exit(1)
"""
            # Avoid real backoff in the subprocess while preserving actual classification.
            # A hard timeout simulated by exit 124 still exercises the cross-module error.
            for name in ("docker","sudo","skopeo"):
                p=fake/name;p.write_text(fake_code);p.chmod(0o755)
            env={**os.environ,"PATH":str(fake)+os.pathsep+os.environ["PATH"],"FAKE_ROOT":tmp,"FAKE_MODE":mode,
                 "RUNNER_TEMP":tmp,"GITHUB_SHA":"a"*40,"GITHUB_STEP_SUMMARY":str(root/"summary"),
                 "ALIYUN_REGISTRY":"registry.example","ALIYUN_NAME_SPACE":"test","ALIYUN_REGISTRY_USER":"test",
                 "ALIYUN_REGISTRY_PASSWORD":"fake-secret","SYNC_ENGINE":"auto","PULL_TIMEOUT_MINUTES":"1","PUSH_TIMEOUT_MINUTES":"1"}
            proc=subprocess.run([sys.executable,str(SCRIPTS/"sync_images.py")],env=env,capture_output=True,text=True,timeout=100)
            report=json.loads((plan/"sync-results.json").read_text())
            return proc,report
    def test_cli_global_stops(self):
        proc,report=self.run_cli("global")
        self.assertEqual(proc.returncode,1,proc.stdout+proc.stderr)
        self.assertEqual([r["state"] for r in report["results"]],["failed","not_run"])
        self.assertTrue(report["finished"])
        self.assertNotIn("Traceback",proc.stderr)
    def test_cli_timeout_continues(self):
        proc,report=self.run_cli("timeout")
        self.assertEqual(proc.returncode,1,proc.stdout+proc.stderr)
        self.assertEqual([r["state"] for r in report["results"]],["failed","success"],proc.stdout+proc.stderr)
        self.assertTrue(report["finished"])
        self.assertIn("RESULT 2/2",proc.stdout)
        self.assertNotIn("Traceback",proc.stderr)

if __name__=="__main__": unittest.main()

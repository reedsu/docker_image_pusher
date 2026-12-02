import sys
import json
from pathlib import Path
import unittest
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import sync_images as legacy
from sync_hybrid import canonical,select_manifest,equivalent,skip_equivalent,digest,route,Hybrid,GZIP,ZSTD
from plan_sync import mappings,incremental,select

def d(x): return "sha256:"+x*64
def meta(types=None):
    return {"manifest":d("a"),"config":d("b"),"platform":"linux/amd64",
            "diff_ids":[d("c")],"layers":[d("d")],"sizes":[42],"types":types or [next(iter(GZIP))],"supported":True}

class HybridTests(unittest.TestCase):
    def setUp(self):
        self.h=Hybrid("registry.example","test","/tmp/auth",60,60)
        self.row={"source":"python:3.11-slim","platform":"","target":"python:3.11-slim"}
        self.pinned="docker.io/library/python@"+d("a")
        self.h.inspect=Mock(return_value=(self.pinned,meta()))
        disk=patch("sync_images.disk_check")
        disk.start();self.addCleanup(disk.stop)
    def test_normalization(self):
        self.assertEqual(canonical("nginx:latest"),"docker.io/library/nginx:latest")
        self.assertEqual(canonical("x/y:1"),"docker.io/x/y:1")
        self.assertEqual(canonical("registry.example:5000/a/b:1"),"registry.example:5000/a/b:1")
    def test_arm_selection(self):
        m={"manifests":[{"digest":d("a"),"platform":{"os":"linux","architecture":"amd64"}},{"digest":d("b"),"platform":{"os":"linux","architecture":"arm64","variant":"v8"}}]}
        self.assertEqual(select_manifest(m,"linux/arm64"),d("b"))
        with self.assertRaises(ValueError): select_manifest(m,"linux/386")
        m["manifests"].append(m["manifests"][1])
        with self.assertRaises(ValueError): select_manifest(m,"linux/arm64")
    def test_equivalence(self):
        self.assertTrue(equivalent(meta(),dict(meta(),manifest=d("e"),layers=[d("f")])))
        self.assertFalse(equivalent(meta(),dict(meta(),config=d("f"))))
        self.assertFalse(equivalent(meta(),dict(meta(),diff_ids=[d("f")])))
        self.assertFalse(equivalent(meta(),None))
        self.assertFalse(equivalent(meta(),dict(meta(),supported=False)))
    def test_strict_skip(self):
        self.assertTrue(skip_equivalent(meta(),dict(meta(),manifest=d("e"))))
        self.assertFalse(skip_equivalent(meta(),dict(meta(),layers=[d("f")])))
        self.assertFalse(skip_equivalent(meta(),dict(meta(),sizes=[99])))
        self.assertFalse(skip_equivalent(meta(),meta([next(iter(ZSTD))])))
    def test_recompressed_not_skipped(self):
        self.h.target_meta=Mock(side_effect=[dict(meta(),layers=[d("f")]),meta()])
        with patch("sync_images.logged") as log:
            self.assertEqual(self.h.copy(self.row)[0],"success")
            log.assert_called_once()
    def test_skopeo_manifest_mismatch(self):
        self.h.target_meta=Mock(side_effect=[None,dict(meta(),manifest=d("e"))])
        with patch("sync_images.logged"):
            with self.assertRaises(legacy.CommandError): self.h.copy(self.row)
    def test_raw_config_integrity(self):
        cfg=json.dumps({"os":"linux","architecture":"amd64","rootfs":{"type":"layers","diff_ids":[d("c")]}}).encode()
        raw=json.dumps({"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json",
                        "config":{"mediaType":"application/vnd.oci.image.config.v1+json","digest":digest(cfg),"size":len(cfg)},
                        "layers":[{"mediaType":"application/vnd.oci.image.layer.v1.tar+gzip","digest":d("d"),"size":42}]}).encode()
        h=Hybrid("registry.example","test","/tmp/auth",60,60)
        with patch("sync_hybrid.subprocess.check_output",side_effect=[raw,raw,cfg]) as cmd:
            self.assertEqual(h.inspect("docker.io/library/python:latest","linux/amd64")[1]["config"],digest(cfg))
            self.assertIn("--raw",cmd.call_args.args[0])
            self.assertIn("--config",cmd.call_args.args[0])
        with patch("sync_hybrid.subprocess.check_output",side_effect=[raw,raw,cfg+b" "]):
            with self.assertRaises(ValueError): h.inspect("docker.io/library/python:latest","linux/amd64")
    def test_login_network_retry(self):
        with patch("sync_images.logged",side_effect=[legacy.CommandError("login",1,"read: connection reset by peer"),None]) as log,patch("sync_images.time.sleep"):
            legacy.login_registry("registry.example","user","password")
            self.assertEqual(log.call_count,2)
        with patch("sync_images.logged",side_effect=legacy.CommandError("login",1,"unauthorized")) as log,patch("sync_images.time.sleep"):
            with self.assertRaises(legacy.GlobalError): legacy.login_registry("registry.example","user","password")
            log.assert_called_once()
    def test_skopeo_login_retry(self):
        with patch("sync_images.logged",side_effect=[legacy.CommandError("login",124,""),None]) as log,patch("sync_images.time.sleep"):
            self.h.login("user","password")
            self.assertEqual(log.call_count,2)
    def test_http_status_not_arbitrary_number(self):
        self.assertEqual(legacy.classify(legacy.CommandError("skopeo-copy",1,"fatal: layer size 503 bytes")),"permanent")
        self.assertEqual(legacy.classify(legacy.CommandError("skopeo-copy",1,"HTTP status code: 503")),"temporary")
    def test_skip_no_write(self):
        self.h.target_meta=Mock(return_value=meta())
        with patch("sync_images.logged") as log,patch("sync_images.copy_one") as docker:
            self.assertEqual(self.h.copy(self.row)[0],"skipped")
            log.assert_not_called();docker.assert_not_called()
    def test_skopeo_then_verify(self):
        self.h.target_meta=Mock(side_effect=[None,meta()])
        with patch("sync_images.logged") as log:
            self.assertEqual(self.h.copy(self.row)[0],"success")
            self.assertIn("--preserve-digests",log.call_args.args[0])
    def test_zstd_uses_docker(self):
        source=meta([next(iter(ZSTD))]);self.h.inspect.return_value=(self.pinned,source)
        self.h.target_meta=Mock(side_effect=[None,meta()])
        with patch("sync_images.copy_one") as docker,patch("sync_images.logged") as log:
            self.assertEqual(self.h.copy(self.row)[1],"docker; metadata verified")
            self.assertEqual(docker.call_args.args[0]["source"],self.pinned)
            log.assert_not_called()
    def test_compatibility_fallback(self):
        self.h.target_meta=Mock(side_effect=[None,meta()])
        with patch("sync_images.logged",side_effect=legacy.CommandError("skopeo-copy",1,"blob type invalid")),patch("sync_images.copy_one") as docker:
            self.assertIn("docker-fallback",self.h.copy(self.row)[1])
            docker.assert_called_once()
    def test_network_no_downgrade(self):
        self.h.target_meta=Mock(return_value=None)
        with patch("sync_images.logged",side_effect=legacy.CommandError("skopeo-copy",124,"")) as log,patch("sync_images.time.sleep"),patch("sync_images.copy_one") as docker:
            with self.assertRaises(legacy.CommandError): self.h.copy(self.row)
            self.assertEqual(log.call_count,3)
            docker.assert_not_called()
    def test_verify_failure(self):
        self.h.target_meta=Mock(return_value=None)
        with patch("sync_images.logged"):
            with self.assertRaises(legacy.CommandError): self.h.copy(self.row)
    def test_source_unknown(self):
        self.h.inspect.side_effect=ValueError("no manifest")
        with patch("sync_images.logged") as log:
            with self.assertRaises(legacy.CommandError): self.h.copy(self.row)
            log.assert_not_called()
    def test_unknown_layer_blocks_write(self):
        self.h.inspect.return_value=(self.pinned,dict(meta(),supported=False))
        with patch("sync_images.logged") as log:
            with self.assertRaises(legacy.CommandError): self.h.copy(self.row)
            log.assert_not_called()
    def test_digest_false_status(self):
        self.assertEqual(legacy.classify(legacy.CommandError("skopeo-copy",1,"Copying blob sha256:"+"a"*61+"429\nfatal: blob type invalid")),"compatibility")
    def test_plan_modes(self):
        old=mappings("nginx\npython:3.10")
        new=mappings("nginx\npython:3.11")
        self.assertEqual(len(new),2)
        self.assertEqual(incremental(new,old),new[1:])
        self.assertEqual(select(new,"nginx"),new[:1])
        self.assertEqual(incremental(new,new,{"nginx:latest"}),new[:1])

if __name__=="__main__": unittest.main()

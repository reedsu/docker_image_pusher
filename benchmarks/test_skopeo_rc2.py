import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from skopeo_rc import classify
from skopeo_rc2 import verify_local, V2S2, GZIP_LAYER

def digest(b):
    return "sha256:"+hashlib.sha256(b).hexdigest()

class RC2Tests(unittest.TestCase):
    def test_digest_does_not_trigger_http(self):
        self.assertEqual(classify(1,"Copying blob sha256:"+"a"*59+"429ab\nfatal: blob type invalid"),"compatibility")
    def test_real_http(self):
        self.assertEqual(classify(1,"HTTP status code: 503"),"transient")
        self.assertEqual(classify(1,"503 Service Unavailable"),"transient")
    def test_auth_priority(self):
        self.assertEqual(classify(1,"unauthorized: blob type invalid"),"global")
    def fixture(self, p):
        raw=b"test layer bytes"
        compressed=gzip.compress(raw)
        cfg=json.dumps({"os":"linux","architecture":"amd64","rootfs":{"type":"layers","diff_ids":[digest(raw)]}}).encode()
        manifest={"mediaType":V2S2,"config":{"digest":digest(cfg),"size":len(cfg)},
                  "layers":[{"mediaType":GZIP_LAYER,"digest":digest(compressed),"size":len(compressed)}]}
        for b in (cfg,compressed):
            (p/digest(b).split(":")[1]).write_bytes(b)
        (p/"manifest.json").write_text(json.dumps(manifest))
        return manifest,{"config_digest":digest(cfg),"platform":"linux/amd64","variant":"","diff_ids":[digest(raw)]}
    def test_good_blob(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)
            _,src=self.fixture(p)
            self.assertTrue(verify_local(p,src)["all_diff_ids_verified"])
    def test_wrong_format(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)
            m,src=self.fixture(p)
            m["layers"][0]["mediaType"]="application/vnd.oci.image.layer.v1.tar+zstd"
            (p/"manifest.json").write_text(json.dumps(m))
            with self.assertRaises(ValueError):
                verify_local(p,src)
    def test_tampered_blob(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)
            m,src=self.fixture(p)
            (p/m["layers"][0]["digest"].split(":")[1]).write_bytes(b"x"*m["layers"][0]["size"])
            with self.assertRaises(ValueError):
                verify_local(p,src)

if __name__=="__main__":
    unittest.main()

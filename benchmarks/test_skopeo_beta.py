import unittest
from copy import deepcopy
from skopeo_beta import compare, choose_platform, same, repo_name, digest

def d(ch):
    return "sha256:"+ch*64

class BetaTests(unittest.TestCase):
    def setUp(self):
        self.image={"manifest_digest":d("a"),"config_digest":d("b"),
                    "platform":"linux/amd64","variant":"","diff_ids":[d("c"),d("d")],
                    "layers":[d("e"),d("f")]}

    def test_same_manifest(self):
        self.assertEqual(compare(self.image,deepcopy(self.image)),"same-manifest")

    def test_manifest_conversion(self):
        other=dict(self.image,manifest_digest=d("f"),layers=[d("0"),d("1")])
        self.assertEqual(compare(self.image,other),"same-config-rootfs")

    def test_changed_config(self):
        self.assertEqual(compare(self.image,dict(self.image,config_digest=d("0"))),"different")

    def test_layer_order(self):
        self.assertEqual(compare(self.image,dict(self.image,diff_ids=list(reversed(self.image["diff_ids"])))),"different")

    def test_platform(self):
        self.assertEqual(compare(self.image,dict(self.image,platform="linux/arm64")),"different")
        self.assertEqual(compare(self.image,dict(self.image,variant="v8")),"different")

    def test_missing_or_malformed(self):
        self.assertFalse(same(compare(self.image,None)))
        self.assertFalse(same(compare(self.image,{})))
        self.assertFalse(same(compare(self.image,dict(self.image,layers=[]))))

    def test_platform_resolution(self):
        manifest={"manifests":[{"digest":d("a"),"platform":{"os":"linux","architecture":"amd64"}},
                   {"digest":d("b"),"platform":{"os":"linux","architecture":"arm64","variant":"v8"}},
                   {"digest":d("c"),"platform":{"os":"unknown","architecture":"unknown"}}]}
        self.assertEqual(choose_platform(manifest,"linux/arm64"),d("b"))
        self.assertEqual(choose_platform(manifest,"linux/amd64"),d("a"))
        with self.assertRaises(ValueError):
            choose_platform(manifest,"linux/386")

    def test_ambiguity_rejected(self):
        item={"digest":d("a"),"platform":{"os":"linux","architecture":"arm64"}}
        with self.assertRaises(ValueError):
            choose_platform({"manifests":[item,item]},"linux/arm64")

    def test_repo_parsing(self):
        self.assertEqual(repo_name("registry.example:5000/team/a:latest"),"registry.example:5000/team/a")
        self.assertEqual(repo_name("docker.io/library/python@"+d("a")),"docker.io/library/python")
        self.assertTrue(digest(b"").startswith("sha256:"))

if __name__=="__main__":
    unittest.main()

import unittest
from unittest.mock import patch
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from plan_sync import mappings, normalized, incremental, select, validate
from sync_images import classify, CommandError, retry, GlobalError

class Planning(unittest.TestCase):
    def test_actual_list(self):
        rows = mappings(Path("images.txt").read_text())
        self.assertTrue(rows)
        self.assertEqual(len(rows), len({x["target"] for x in rows}))

    def test_add_delete_tag(self):
        old = mappings("nginx\npython:3.10\nalpine\n")
        new = mappings("nginx:latest\npython:3.11\nmetacubex/mihomo:latest\n")
        self.assertEqual([x["target"] for x in incremental(new, old)], ["python:3.11", "mihomo:latest"])

    def test_order_comments(self):
        old = mappings("nginx\nalpine\n")
        new = mappings(" # comment\n  alpine:latest\n\nnginx\n")
        self.assertEqual(incremental(new, old), [])

    def test_namespaces(self):
        old = mappings("aaa/nginx\n")
        new = mappings("aaa/nginx\nbbb/nginx\n")
        self.assertEqual([x["target"] for x in incremental(new, old)], ["aaa_nginx:latest", "bbb_nginx:latest"])

    def test_collision(self):
        with self.assertRaises(ValueError):
            mappings("foo.example/a/nginx\nbar.example/a/nginx\n")

    def test_platform_and_digest(self):
        digest = "a" * 64
        rows = mappings(f"--platform linux/arm64 xiaoyaliu/alist\nrepo/test:1@sha256:{digest}")
        self.assertEqual(rows[0]["target"], "linux_arm64_alist:latest")
        self.assertEqual(rows[1]["target"], "test:1")
        self.assertEqual(rows[1]["source"], f"repo/test:1@sha256:{digest}")
        self.assertEqual(select(rows, "--platform=linux/arm64 xiaoyaliu/alist"), rows[:1])

    def test_selected_and_invalid(self):
        rows = mappings("nginx\nalpine\n")
        self.assertEqual(select(rows, "nginx,alpine:latest"), rows)
        for value in ["unknown", "nginx; echo bad", "--privileged nginx", ""]:
            with self.assertRaises(ValueError):
                select(rows, value)

    def test_missing_baseline_and_dirty_revert(self):
        rows = mappings("nginx\nalpine\n")
        self.assertEqual(incremental(rows, None), rows)
        self.assertEqual(incremental(rows, rows, {"nginx:latest"}), rows[:1])

    def test_duplicate(self):
        self.assertEqual(len(mappings("nginx\nnginx:latest\n")), 1)

    def test_snapshot_identity(self):
        rows = normalized(mappings("nginx"))
        sha = "a"*40
        run = {"head_sha":sha,"id":123,"run_attempt":1,"conclusion":"success"}
        identity = {"repository":"owner/repo","destination":"dest"}
        data = {"schema":1, **identity, "sha":sha,"run_id":"123","attempt":"1",
                "mapping":rows,"pending":rows,"mode":"incremental"}
        with patch("plan_sync.current_mapping", return_value=rows):
            self.assertEqual(validate(data,run,identity,True),data)
            with self.assertRaises(ValueError):
                validate(dict(data,mode="selected"),run,identity,True)
            with self.assertRaises(ValueError):
                validate(dict(data,attempt="2"),run,identity,True)
            with self.assertRaises(ValueError):
                validate(dict(data,mapping=[]),run,identity,True)

class Errors(unittest.TestCase):
    def test_classes(self):
        for stage, code, tail, result in [
            ("pull",124,"","temporary"), ("pull",1,"503 Service Unavailable","temporary"),
            ("pull",1,"manifest unknown","permanent"), ("pull",1,"no matching manifest","permanent"),
            ("pull",1,"no space left on device","global"), ("push",1,"unauthorized","global"),
            ("login",1,"denied","global")]:
            self.assertEqual(classify(CommandError(stage,code,tail)),result)

    def test_retry(self):
        with patch("sync_images.time.sleep") as sleep:
            from unittest.mock import Mock
            action = Mock(side_effect=[CommandError("pull",124,""), CommandError("pull",1,"503"), "ok"])
            self.assertEqual(retry(action,"pull"),"ok")
            self.assertEqual(action.call_count,3)
            self.assertEqual(sleep.call_count,2)
            action = Mock(side_effect=CommandError("pull",1,"manifest unknown"))
            with self.assertRaises(CommandError):
                retry(action,"pull")
            self.assertEqual(action.call_count,1)
            action = Mock(side_effect=CommandError("pull",1,"no space left"))
            with self.assertRaises(GlobalError):
                retry(action,"pull")
            self.assertEqual(action.call_count,1)

if __name__ == "__main__":
    unittest.main()

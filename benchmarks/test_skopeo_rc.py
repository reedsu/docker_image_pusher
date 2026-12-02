import unittest
from skopeo_rc import classify, fallback_allowed

class RoutingTests(unittest.TestCase):
    def test_blob_error(self):
        self.assertTrue(fallback_allowed(1,"writing blob: uploading layer chunked: unknown: blob type invalid"))
    def test_format(self):
        self.assertTrue(fallback_allowed(1,"unsupported media type"))
    def test_success(self):
        self.assertFalse(fallback_allowed(0,"blob type invalid"))
    def test_timeout(self):
        self.assertEqual(classify(124,""),"transient")
        self.assertFalse(fallback_allowed(124,"blob type invalid"))
    def test_network(self):
        self.assertEqual(classify(1,"connection reset by peer"),"transient")
        self.assertFalse(fallback_allowed(1,"503 Service Unavailable"))
    def test_auth(self):
        self.assertEqual(classify(1,"unauthorized"),"global")
        self.assertFalse(fallback_allowed(1,"denied: blob type invalid"))
    def test_disk(self):
        self.assertEqual(classify(1,"no space left on device"),"global")
    def test_unknown(self):
        self.assertEqual(classify(1,"unknown error"),"unknown")
        self.assertFalse(fallback_allowed(1,"unknown error"))

if __name__=="__main__":
    unittest.main()

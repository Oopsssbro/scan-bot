import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import x_heat

class T(unittest.TestCase):
    cfg = {"no_ca_cashtag_ignore": ["AKT", "ZEC"]}
    def test_major_only(self):
        self.assertTrue(x_heat._no_ca_major({"cashtags": ["$akt"]}, self.cfg))
    def test_mixed_kept(self):
        self.assertFalse(x_heat._no_ca_major({"cashtags": ["ZEC", "PHP"]}, self.cfg))
    def test_empty_cfg(self):
        self.assertFalse(x_heat._no_ca_major({"cashtags": ["ZEC"]}, {}))

if __name__ == "__main__":
    unittest.main()

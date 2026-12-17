"""What the extractor keeps for the lookups. Run: python -m unittest discover -s tests"""
import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_pads as board      # noqa: E402  (its made-up board: U1.2 and J1.1 are joined by a trace, net B)

sys.path.insert(0, str(board.ROOT))
from locator2 import lookup      # noqa: E402


class Netlist(unittest.TestCase):
    def load(self, netlist, *args):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / "src", Path(tmp) / "geometry.json.gz"
            src.mkdir()
            (src / "top.gtl").write_text(board.gerber(True))
            (src / "top.gts").write_text(board.gerber(False))
            (src / "bottom.gbl").write_text("%FSLAX33Y33*%\n%MOMM*%\n%ADD11C,1.6*%\nD11*\nX12000Y20000D03*\nX16000Y20000D03*\nM02*\n")
            (src / "holes.drl").write_text("M48\nMETRIC,TZ\nT1C0.800\n%\nG90\nG05\nT1\nX12.000Y20.000\nX16.000Y20.000\nM30\n")
            (src / "board.ipc").write_text(netlist)
            r = subprocess.run([sys.executable, "-m", "locator2.extract", str(src), str(out), str(Path(tmp) / "silk.gz"), *args],
                               cwd=board.ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(gzip.decompress(out.read_bytes()))
        return data, lookup.Board("x", data)

    def labels(self, b):
        return {f"{p.part}.{p.no}": p.label for own in b.pins.values() for p in own if p.label}

    def test_all_agree(self):
        data, b = self.load(board.netlist())
        self.assertEqual(self.labels(b), {})
        self.assertFalse(any("netlist" in c or "pads" in c for c in data["components"]))
        self.assertEqual([(p.no, p.side, b.net_name(p.net)) for p in b.pins["U1"]], [("1", "t", "A"), ("2", "t", "B"), ("3", "t", "C")])
        self.assertEqual([p.side for p in b.pins["J1"]], ["", ""])
        self.assertEqual(b.pins["J1"][0].net, b.pins["U1"][1].net)

    def test_other_name_than_the_copper(self):
        text = board.netlist().replace(f"327{'B':<14}", f"327{'WRONG':<14}")
        text = text.replace("999", f"317{'B':<14}   {'VIA':<6}      D0315PA00X{round(12 / .00254):+07d}Y{round(20 / .00254):+07d}X0630Y0630R000 S0\n999")
        self.assertEqual(self.labels(self.load(text)[1]), {"U1.2": "WRONG"})

    def test_not_connected_counts_only_on_a_named_net(self):
        text = board.netlist().replace(f"327{'B':<14}", f"327{'N/C':<14}").replace(f"327{'C':<14}", f"327{'N/C':<14}")
        self.assertEqual(self.labels(self.load(text)[1]), {"U1.2": "N/C"})

    def test_pads_without_numbers(self):
        text = board.netlist()
        for pin in "123":
            text = text.replace(f"-{pin:<4}", "     ")
        data, b = self.load(text)
        self.assertFalse(any("pins" in c for c in data["components"]))
        self.assertEqual([(p.no, p.net > 0) for p in b.pins["U1"]], [("", True)] * 3)
        u1 = next(c for c in data["components"] if c["n"] == "U1")
        u1["pins"] = [[12, -10, "2"]]            # numbered by hand in the admin site
        self.assertEqual([p.no for p in lookup.Board("x", data).pins["U1"]], ["2", "", ""])

    def test_protected_board(self):
        _, b = self.load(board.netlist(), "pads-only")
        self.assertEqual([b.net_name(p.net) for p in b.pins["U1"]], ["A", "B", "C"])


if __name__ == "__main__":
    unittest.main()

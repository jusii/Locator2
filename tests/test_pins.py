"""Pin numbers, from the board files to the published data. Run: python -m unittest discover -s tests"""
import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from locator2 import ipc356, overrides      # noqa: E402

# A made-up board, in mm. U1 has three surface pads, J1 two holes.
#   U1.1 -- J1.1 by a trace (SIG)    U1.2 alone (the netlist wrongly says SIG)    U1.10 -- J1.2 (GND)
SMD = [("1", 10, 10, "SIG"), ("2", 12, 10, "SIG"), ("10", 14, 10, "GND")]
THT = [("1", 10, 20, "SIG"), ("2", 14, 20, "GND")]


def um(v):
    return f"{round(v * 1000):d}"


def gerber(smd):
    lines = ["%FSLAX33Y33*%", "%MOMM*%", "%ADD10R,1.0X1.0*%", "%ADD11C,1.6*%", "%ADD12C,0.3*%", "G01*"]
    if smd:
        lines += ["D10*"] + [f"X{um(x)}Y{um(y)}D03*" for _, x, y, _ in SMD]
    lines += ["D11*"] + [f"X{um(x)}Y{um(y)}D03*" for _, x, y, _ in THT]
    if smd:
        lines += ["D12*"] + [f"X{um(x)}Y10000D02*\nX{um(x)}Y20000D01*" for x in (10, 14)]
    return "\n".join(lines + ["M02*"]) + "\n"


def ipc():
    def du(v):
        return f"{round(v / ipc356.INCH):+07d}"
    rows = [f"327{net:<14}   {'U1':<6}-{pin:<4}       A01X{du(x)}Y{du(y)}X0394Y0394R000 S2" for pin, x, y, net in SMD]
    rows += [f"317{net:<14}   {'J1':<6}-{pin:<4} D0315PA00X{du(x)}Y{du(y)}X0630Y0630R000 S0" for pin, x, y, net in THT]
    return "\n".join(["P  JOB   TEST", "P  UNITS CUST 0", *rows, "999"]) + "\n"


def drill():
    holes = [f"X{x:.3f}Y{y:.3f}" for _, x, y, _ in THT]
    return "\n".join(["M48", "METRIC,TZ", "T1C0.800", "%", "G90", "G05", "T1", *holes, "M30"]) + "\n"


KICAD = """(kicad_pcb (version 20221018) (generator pcbnew)
 (layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (net 0 "") (net 1 "SIG")
 (footprint "x:SOT" (layer "F.Cu") (at 10 10)
  (fp_text reference "Q1" (at 0 0) (layer "F.SilkS")) (fp_text value "BC" (at 0 0) (layer "F.Fab"))
  (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG"))
  (pad "A2" smd rect (at 3 0) (size 1 1) (layers "F.Cu") (net 1 "SIG"))
  (pad "" smd rect (at 6 0) (size 1 1) (layers "F.Cu"))))
"""


class Board(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.src = self.dir / "src"
        self.src.mkdir()

    def gerbers(self):
        (self.src / "top.gtl").write_text(gerber(True))
        (self.src / "bottom.gbl").write_text(gerber(False))
        (self.src / "holes.drl").write_text(drill())
        (self.src / "board.ipc").write_text(ipc())

    def extract(self, *args):
        out = self.dir / "geometry.json.gz"
        r = subprocess.run([sys.executable, "-m", "locator2.extract", str(self.src), str(out), str(self.dir / "silk.gz"), *args],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(gzip.decompress(out.read_bytes()))

    def pins(self, data, name):
        return {p[0]: p for p in next(c for c in data["components"] if c["n"] == name)["pins"]}

    def test_ipc_pins_reach_the_viewer(self):
        self.gerbers()
        data = self.extract()
        u, j = self.pins(data, "U1"), self.pins(data, "J1")
        self.assertEqual(list(u), ["1", "2", "10"])             # by number, not as text
        self.assertEqual((u["1"][1], u["1"][2], u["1"][5]), (10, -10, "t"))
        self.assertEqual(j["1"][5], "")
        self.assertEqual(u["1"][6], j["1"][6])
        self.assertEqual(u["10"][6], j["2"][6])
        self.assertEqual(data["names"][str(u["10"][6])], "GND")

    def test_pin_cut_off_from_its_net_keeps_its_own_copper(self):
        self.gerbers()
        u = self.pins(self.extract(), "U1")
        self.assertNotEqual(u["1"][6], u["2"][6])
        self.assertEqual(len(u["1"]), 7)

    def test_wrong_name_is_marked(self):
        self.gerbers()
        # U1.10 sits on the GND copper, but the netlist calls it SIG
        text = ipc().replace(f"327{'GND':<14}", f"327{'SIG':<14}").replace(
            "999", f"317{'GND':<14}   {'VIA':<6}      D0315PA00X{round(14 / ipc356.INCH):+07d}Y{round(20 / ipc356.INCH):+07d}X0630Y0630R000 S0\n999")
        (self.src / "board.ipc").write_text(text)
        u = self.pins(self.extract(), "U1")
        self.assertEqual(u["10"][7], "SIG")

    def test_protected_board_has_pins_but_no_traces(self):
        self.gerbers()
        data = self.extract("pads-only")
        self.assertTrue(data["protected"])
        self.assertEqual(list(self.pins(data, "U1")), ["1", "2", "10"])
        widest = max(i["b"][3] - i["b"][1] for l in data["layers"] for i in l["islands"])
        self.assertLess(widest, 2)                              # the 10 mm traces are not there

    def test_renamed_part_keeps_its_pins(self):
        self.gerbers()
        data = self.extract()
        overrides.edit_component(data, overrides.empty(), "U1", "t", name="U99")
        self.assertIn("10", self.pins(data, "U99"))

    def test_exported_netlist_has_pins(self):
        self.gerbers()
        path = self.dir / "out.ipc"
        path.write_text(ipc356.write(self.extract(), "Test", 2))
        self.assertTrue(all(len(l) == 80 for l in path.read_text().splitlines() if l[:3] in ("317", "327")))
        got = {(p["comp"], p["pin"]) for p in ipc356.read(path)["pads"]}
        self.assertEqual(got, {("U1", p[0]) for p in SMD} | {("J1", p[0]) for p in THT})

    def test_without_pin_numbers(self):
        self.gerbers()
        text = ipc()
        for pin in ("1", "2", "10"):
            text = text.replace(f"-{pin:<4}", "     ")
        (self.src / "board.ipc").write_text(text)
        self.assertFalse(any("pins" in c for c in self.extract()["components"]))

    def test_kicad_pins(self):
        (self.src / "b.kicad_pcb").write_text(KICAD)
        self.assertEqual(list(self.pins(self.extract(), "Q1")), ["1", "A2"])


if __name__ == "__main__":
    unittest.main()

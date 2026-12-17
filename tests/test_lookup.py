"""The lookups and their web addresses, on a made-up board. Run: python -m unittest discover -s tests"""
import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = tempfile.TemporaryDirectory()
os.environ["LOCATOR2_DATA"] = _tmp.name        # before store is imported

from locator2 import lookup, public, store      # noqa: E402


def sq(x, y, r=0.3):
    return f"M{x - r} {y - r}L{x + r} {y - r}L{x + r} {y + r}L{x - r} {y + r}Z"


def bar(x0, y0, x1, y1, r=0.1):
    return f"M{x0 - r} {y0 - r}L{x1 + r} {y0 - r}L{x1 + r} {y1 + r}L{x0 - r} {y1 + r}Z"


def quad(n, cx, cy, half=4.0):
    """Pads of a chip with n pins a side, pin 1 at the top left corner of the left side, counter-clockwise."""
    run = [(i - (n - 1) / 2) for i in range(n)]
    return ([(cx - half, cy + t) for t in run] + [(cx + t, cy + half) for t in run] +
            [(cx + half, cy - t) for t in run] + [(cx + t * -1, cy - half) for t in run])


def geometry(protected=False):
    """U1: 20 pins. U1.1 -> via -> bottom -> via -> U2.1 on net 1 (_SIG). Screen axes, mm."""
    u1 = quad(5, 10, 10)
    pins = [[str(i + 1), x, y, 0.6, 0.6, "t", 100 + i] for i, (x, y) in enumerate(u1)]
    pins[0][6] = 1
    pins[1][6] = 2                      # _SIG as well, but cut off from net 1
    pins[2] = pins[2][:6] + [3, "_SIG"]     # the netlist says _SIG, the copper says GND
    u2 = [["1", 40, 8, 0.6, 0.6, "t", 1], ["2", 40, 12, 0.6, 0.6, "t", 3]]
    top = [{"n": 1, "b": [0, 0, 1, 1], "d": bar(u1[0][0] - 2, u1[0][1], *u1[0])}, {"n": 1, "b": [0, 0, 1, 1], "d": bar(35, 8, 40, 8)},
           {"n": 3, "b": [0, 0, 1, 1], "d": sq(40, 12), "p": ""}]
    bottom = [{"n": 1, "b": [0, 0, 1, 1], "d": bar(4, 8, 35, 8)}]
    u3 = [["", 20 + i, 20, 0.6, 0.6, "b", 3] for i in range(3)]
    pads = {side: [[p[1], p[2], p[3], p[4], p[6]] for p in pins + u2 + u3 if p[5] == side] for side in "tb"}
    xy = [[p[1], p[2], p[0]] for p in pins]
    return {"unit": "mm", "bbox": [0, 0, 60, 30], "silk": [], "protected": protected, "nets": 120,
            "layers": [{"name": "top", "islands": top, "pads": pads["t"], "pp": ""}, {"name": "bottom", "islands": bottom, "pads": pads["b"], "pp": ""}],
            "holes": [[4, 8, 0.4, 1], [35, 8, 0.4, 1]], "outline": [], "names": {"1": "_SIG", "2": "_SIG", "3": "GND"},
            "alts": {}, "parts": {"1": ["U1", "U2"], "2": ["U1"], "3": ["U1", "U2"]}, "renamed": {},
            "components": [{"n": "U1", "v": "CHIP", "p": "PLCC20", "s": "t", "b": [5, 5, 15, 15], "pins": xy,
                            "netlist": [[pins[2][1], pins[2][2], "_SIG"]]},
                           {"n": "U2", "v": "", "p": "", "s": "t", "b": [39, 7, 41, 13], "pins": [[p[1], p[2], p[0]] for p in u2]},
                           {"n": "U3", "v": "", "p": "", "s": "b", "b": [19, 19, 24, 21],
                            "pads": [p[1:3] for p in u3]}]}


def add(slug, public_, key=None, **kw):
    path = store.geometry_path(slug)
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress(json.dumps(geometry(**kw)).encode()))
    with store.db() as con:
        con.execute("INSERT INTO boards(slug,title,status,created,protected,public,layers,nets,holes,share_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (slug, slug, "ready", "2026-01-01", int(bool(kw.get("protected"))), public_, '["top","bottom"]', 120, 2, key))


add("open", 1)
add("closed", 1, protected=True)
add("hidden", 0)
add("secret", store.SECRET, key="k" * 20)


def get(path, **params):
    """Call the site as a visitor would: (status, JSON)."""
    import asyncio
    from urllib.parse import unquote, urlencode
    sent = []

    async def run():
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)
        await public.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                          "path": unquote(path), "raw_path": path.encode(), "query_string": urlencode(params).encode(),
                          "headers": [(b"host", b"test")], "client": ("127.0.0.1", 1), "server": ("test", 80), "root_path": ""},
                         receive, send)
    asyncio.run(run())
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    status = sent[0]["status"]
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body.decode()


class UnusedPins(unittest.TestCase):
    def test_pads_the_netlist_leaves_out(self):
        # a row of six with pin 4 missing from the netlist; a pad of another size and one outside are not the part's
        row = [[10 + i, 10, 0.5, 1.5, i + 1] for i in range(6)]
        part = {"n": "U1", "s": "t", "b": [9.7, 9, 15.3, 11], "pins": [[10 + i, 10, str(i + 1)] for i in range(6) if i != 3]}
        for nudge in (-0.004, 0, 0.004):
            part["pins"][0][0] = 10 + nudge
            pads = row + [[12.5, 10.9, 0.2, 0.2, 8], [20, 10, 0.5, 1.5, 9]]
            own = lookup.Board("x", {"layers": [{"name": "top", "islands": [], "pads": pads}], "components": [part]}).pins["U1"]
            self.assertEqual([(p.no, p.x) for p in own], [("1", 10), ("2", 11), ("3", 12), ("5", 14), ("6", 15), ("", 13)])


class Places(unittest.TestCase):
    def setUp(self):
        self.board = lookup.load("open")

    def place(self, pin, turn=0):
        return self.board.place(self.board.pin(pin)[0], turn)

    def test_four_sides(self):
        self.assertEqual(self.place("U1.1"), "left side, 1st of 5 from the top")
        self.assertEqual(self.place("U1.7"), "bottom row, 2nd of 5 from the left")
        self.assertEqual(self.place("U1.10"), "bottom row, 1st of 5 from the right")
        self.assertEqual(self.place("U1.16"), "top row, 1st of 5 from the right")

    def test_turned(self):
        self.assertEqual(self.place("U1.1", 90), "top row, 1st of 5 from the right")
        self.assertEqual(self.place("U1.1", 180), "right side, 1st of 5 from the bottom")
        self.assertEqual(self.place("U1.1", 270), "bottom row, 1st of 5 from the left")

    def test_counting_direction(self):
        for turn in lookup.TURNS:
            self.assertEqual(self.board.counting("U1", turn)["numbers_run"], "counter-clockwise")

    def test_bottom_side_is_mirrored(self):
        pads = self.board.pins["U3"]                    # x = 20, 21, 22 seen from the top
        self.assertEqual(self.board.place(pads[0], 0), "1st of 3 from the right")
        self.assertEqual(self.board.place(pads[0], 90), "1st of 3 from the top")

    def test_grid_and_two_rows(self):
        rows = lookup.rows_of([(x, y) for y in range(4) for x in range(5)])
        self.assertEqual(rows[6][:3], ("row 2 of 4 from the top", 1, 5))
        rows = lookup.rows_of([(x, y * 2 + x % 2) for x in range(4) for y in range(9)])      # staggered
        self.assertEqual(rows[10][:3], ("column 2 of 4 from the left", 1, 9))
        rows = lookup.rows_of([(x, y) for x in (0, 7) for y in range(8)])
        self.assertEqual(rows[9], ("right side", 1, 8, "y"))


class Answers(unittest.TestCase):
    def ask(self, what, slug="open", **q):
        status, body = get(f"/api/boards/{slug}/{what}", **q)
        self.assertEqual(status, 200, body)
        return body

    def test_net(self):
        b = self.ask("nets/_SIG")
        self.assertEqual([p["pin"] for p in b["pins"]], ["U1.1", "U2.1"])
        self.assertEqual(len(b["doubts"]), 2)           # U1.2 cut off, U1.3 on GND copper
        self.assertIn("U1.2", b["doubts"][0])
        self.assertIn("GND", b["doubts"][1])
        self.assertEqual(b["see_it"], "http://test/?board=open#name=_SIG")

    def test_net_limit(self):
        b = self.ask("nets/_SIG", limit=1)
        self.assertEqual((len(b["pins"]), b["pins_total"]), (1, 2))
        self.assertIn("limit=2", b["more"])

    def test_unknown_net_suggests(self):
        status, body = get("/api/boards/open/nets/SIG")
        self.assertEqual((status, body["did_you_mean"]), (404, ["_SIG"]))

    def test_unnamed_net(self):
        b = self.ask("pins/U1.5")
        self.assertTrue(b["net"].startswith("unnamed net #"))
        self.assertTrue(self.ask(f"nets/{b['net_number']}")["see_it"].endswith(f"#net={b['net_number']}"))

    def test_net_of_one_pin(self):
        n = self.ask("pins/U1.5")["net_number"]
        self.assertIn("connected to no other pin", self.ask(f"nets/{n}")["note"])

    def test_piece_of_a_net(self):
        b = self.ask("nets/2")                          # U1.2, cut off from the rest of _SIG
        self.assertEqual(([p["pin"] for p in b["pins"]], b["piece_of"]), (["U1.2"], 1))
        self.assertEqual(len(b["doubts"]), 1)
        self.assertIn("not joined", b["note"])
        self.assertTrue(b["see_it"].endswith("#net=2"))
        self.assertNotIn("piece_of", self.ask("nets/1"))

    def test_where_a_part_is(self):
        rows = {p["pin"]: p["part_is_at"] for p in self.ask("nets/GND")["pins"]}
        self.assertTrue(rows["U2.2"].endswith("67% from the left, 33% from the top"), rows["U2.2"])
        self.assertTrue(rows["U3"].endswith("seen from the bottom side"))

    def test_pin(self):
        b = self.ask("pins/u1.3", turn=90)
        self.assertEqual((b["pin"], b["net"]), ("U1.3", "GND"))
        self.assertEqual(b["place"], "top row, 3rd of 5 from the left")       # the middle one
        self.assertEqual(b["beside_it"]["right"], "U1.2 _SIG")
        self.assertEqual(len(b["doubts"]), 1)
        self.assertEqual(b["see_it"], "http://test/?board=open&turn=90#pin=U1.3")

    def test_part_without_pin_numbers(self):
        b = self.ask("parts/U3")
        self.assertNotIn("pin", b["pins"][0])
        self.assertIn("no pin numbers", b["note"])
        self.assertEqual(get("/api/boards/open/pins/U3.1")[0], 404)

    def test_search_and_shared(self):
        b = self.ask("search", q="sig")
        self.assertEqual(b["nets"][0]["net"], "_SIG")
        self.assertIn("doubts", b["nets"][0])
        b = self.ask("shared", a="U1", b="U2")
        self.assertEqual([n["net"] for n in b["nets"]], ["_SIG", "GND"])

    def test_path(self):
        b = self.ask("path", **{"from": "U1.1", "to": "U2.1"})
        self.assertEqual([(s["layer"], s["to"]) for s in b["steps"]], [("top", "via"), ("bottom", "via"), ("top", "U2.1")])
        self.assertEqual(b["steps"][0]["at"], {"x": 4, "y": 8})
        self.assertEqual(b["steps"][0]["top_side"], "about 2 pin spacings left of U1.1")
        b = self.ask("path", turn=90, **{"from": "U1.1", "to": "U2.1"})
        self.assertEqual(b["steps"][0]["top_side"], "about 2 pin spacings above U1.1")
        b = self.ask("path", **{"from": "U1.2", "to": "U2.1"})
        self.assertFalse(b["connected"])
        self.assertIn("two separate pieces", b["note"])
        self.assertTrue(b["doubts"])

    def test_netlist(self):
        b = self.ask("netlist.json")
        self.assertEqual(next(n for n in b["nets"] if n["number"] == 1)["pins"], ["U1.1", "U2.1"])
        self.assertEqual({d["kind"] for d in b["doubts"]}, {"cut off", "different net"})

    def test_doubts(self):
        b = self.ask("doubts")
        self.assertEqual([(d["pin"], d["kind"]) for d in b["doubts"]], [("U1.2", "cut off"), ("U1.3", "different net")])

    def test_long_search_says_it_is_cut(self):
        self.assertIn("more", lookup.search(lookup.load("open"), "u", limit=1))
        self.assertNotIn("more", self.ask("search", q="sig"))

    def test_bad_turn(self):
        self.assertEqual(get("/api/boards/open/nets/_SIG", turn=45)[0], 400)

    def test_guide(self):
        status, text = get("/llms.txt")
        self.assertEqual(status, 200)
        self.assertIn("http://test/api/boards", text)
        self.assertNotIn("{site}", text)


class Access(unittest.TestCase):
    LOOKUPS = ("about", "nets/_SIG", "pins/U1.1", "parts/U1", "search?q=sig", "shared?a=U1&b=U2", "doubts",
               "path?from=U1.1&to=U2.1", "netlist.json")

    def ask(self, slug, what, **q):
        path, _, query = what.partition("?")
        return get(f"/api/boards/{slug}/{path}", **dict(p.split("=") for p in query.split("&") if p), **q)

    def test_hidden_and_secret_look_like_no_board(self):
        for what in self.LOOKUPS:
            none = self.ask("nosuch", what)
            self.assertEqual(none[0], 404)
            for slug, q in (("hidden", {}), ("secret", {}), ("secret", {"key": "wrong"}), ("hidden", {"key": "k" * 20})):
                self.assertEqual(self.ask(slug, what, **q), none, (slug, what))
            self.assertEqual(self.ask("secret", what, key="k" * 20)[0], 200, what)

    def test_protected_board(self):
        for what in self.LOOKUPS:
            status, body = self.ask("closed", what)
            if what.startswith("path"):
                self.assertEqual(status, 403)
                self.assertNotIn("steps", body)
            else:
                self.assertEqual(status, 200)
                self.assertNotIn('"via"', json.dumps(body))
        self.assertEqual(self.ask("closed", "pins/U1.1")[1]["pin"], "U1.1")


if __name__ == "__main__":
    unittest.main()

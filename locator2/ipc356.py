"""IPC-D-356A netlists: the bare-board test netlist CAD programs write next to their Gerbers.

read() turns one into the same pads-and-components form as a Sprint Layout file, so it names
the nets and places the parts of a Gerber upload. write() makes one from a board's published
data, for CAM programs, testers and anything else that reads the format.

Fixed 80-column records, as KiCad writes them (pcbnew/exporters/export_d356.cpp):
  1-3 record type (317 plated hole, 327 surface pad, 367 unplated hole, 307 blind/buried via)
  4-17 net name, 21-26 reference designator, 27 '-', 28-31 pin, 32 'M' (no pin)
  33-38 'D' + hole diameter + 'P'/'U', then A<access>X<x>Y<y>X<w>Y<h>R<rotation> S<mask>
Access 00 = through, 01 = top, the last layer number = bottom. Units: CUST 0 = 0.0001 inch.
"""
import re

import shapely
from shapely.strtree import STRtree

INCH = 0.00254          # mm per 0.0001 inch, the unit of "CUST 0" (and "CUST 2")
MICRON = 0.001          # mm per unit of "CUST 1" and "SI"
SUFFIXES = (".ipc", ".356", ".d356", ".ipc356", ".net", ".tst")
FEATURE = re.compile(r"A(\d{1,2})\s*X\s*([+-]?\d+)\s*Y\s*([+-]?\d+)(?:\s*X\s*(\d+)(?:\s*Y\s*(\d+))?)?(?:\s*R\s*(\d+))?")


class IpcError(Exception):
    pass


def looks_like(path):
    """True for an IPC-D-356 file, whatever it is called: Gerber and drill files start quite differently."""
    try:
        with open(path, "rb") as f:
            head = f.read(8192).decode("latin-1")
    except OSError:
        return False
    lines = [l for l in head.splitlines()[:-1] if l.strip()]       # the last line may be cut off
    # every line is a comment (C), a parameter (P), or starts with a 3-digit record code
    return any(re.match(r"P\s+(JOB|UNITS|CODE|VER|NNAME)", l) for l in lines) and \
        all(re.match(r"(C|P)\s|\d{3}", l) for l in lines)


def read(path):
    """{'pads': [...], 'components': {...}, 'scale': mm per unit} in Gerber coordinates (y up), in mm."""
    scale, aliases, records, ours = INCH, {}, [], False
    with open(path, "rb") as f:
        text = f.read(50_000_000).decode("latin-1")
    for line in text.splitlines():
        if line.startswith("C") and "written by Locator2" in line:
            ours = True                                 # its NET123 names are only numbers, not names
        if line.startswith("P  "):
            m = re.match(r"P\s+UNITS\s+(\S+)(?:\s+(\S+))?", line)
            if m:
                unit = " ".join(filter(None, m.groups())).upper()
                scale = MICRON if unit in ("CUST 1", "SI") else INCH
            m = re.match(r"P\s+NNAME(\S+)\s+(.+?)\s*$", line)
            if m:
                aliases[m.group(1)] = m.group(2)
            continue
        kind = line[:3]
        if kind not in ("317", "327", "367", "307"):
            continue                                    # comments, 027 continuations, 999 and the rest
        f = FEATURE.search(line, 38) or FEATURE.search(line)
        if not f:
            continue
        net = line[3:17].strip()
        net = aliases.get(net, net)
        hole = line[32:38]
        records.append({
            "kind": kind, "net": "" if net.upper() == "N/C" else net,
            "ref": line[20:26].strip(), "pin": line[27:31].strip(),
            "drill": int(hole[1:5]) if hole[:1] == "D" and hole[1:5].isdigit() else 0,
            "access": int(f.group(1)), "x": int(f.group(2)), "y": int(f.group(3)),
            "w": int(f.group(4) or 0), "h": int(f.group(5) or 0)})
    if not records:
        raise IpcError("no test records found")
    if ours:
        for r in records:
            if re.fullmatch(r"NET\d+", r["net"]):
                r["net"] = ""
    return build(records, scale)


def build(records, scale):
    bottom = max((r["access"] for r in records), default=0)
    pads, components = [], {}
    for r in records:
        x, y = r["x"] * scale, r["y"] * scale
        w = r["w"] * scale or r["drill"] * scale or 0.5
        h = r["h"] * scale or w                         # a round pad gives no height
        tht = r["access"] == 0 or r["kind"] in ("317", "367")
        if tht:
            layer = "top"
        elif r["access"] <= 1:
            layer = "top"
        elif r["access"] == bottom:
            layer = "bottom"
        else:
            layer = f"inner{r['access'] - 1}"
        ref = r["ref"]
        comp = ref if ref and ref.upper() != "VIA" and r["kind"] != "307" else None
        if comp:
            c = components.setdefault(comp, {"name": comp, "value": "", "package": "", "side": "",
                                             "box": None, "pos": None})
            if not tht and not c["side"]:
                c["side"] = layer if layer in ("top", "bottom") else ""
            ext = (x - w / 2, y - h / 2, x + w / 2, y + h / 2)
            b = c["box"]
            c["box"] = ext if b is None else (min(b[0], ext[0]), min(b[1], ext[1]), max(b[2], ext[2]), max(b[3], ext[3]))
        pads.append({"x": x, "y": y, "layer": layer, "tht": tht, "label": r["net"], "comp": comp, "pin": r["pin"],
                     "outline": [(x - w / 2, y - h / 2), (x + w / 2, y - h / 2), (x + w / 2, y + h / 2), (x - w / 2, y + h / 2)],
                     "r": max(w, h) / 2})
    for c in components.values():
        c["side"] = c["side"] or "top"
    return {"pads": pads, "components": components, "scale": scale}


def rescaled(lay, factor):
    """The same netlist read in other units (files that say inches but mean microns, or the other way)."""
    pads = []
    for p in lay["pads"]:
        pads.append(dict(p, x=p["x"] * factor, y=p["y"] * factor, r=p["r"] * factor,
                         outline=[(x * factor, y * factor) for x, y in p["outline"]]))
    comps = {}
    for k, c in lay["components"].items():
        b = c["box"]
        comps[k] = dict(c, box=tuple(v * factor for v in b) if b else None)
    return {"pads": pads, "components": comps, "scale": lay["scale"] * factor}


# ---- writing ----

def features(data):
    """Every hole and every outer-layer pad not on a hole, with its net and the part it belongs to.

    data is a board's published geometry (screen axes: y down). Each entry: x, y, w, h (pad size),
    drill (0 for a surface pad), net (0 = none), part ('' = none: a via or loose pad),
    side ('t'/'b' for surface pads, None for holes), mech (a hole with no copper at all),
    pin (its pin number, '' where the board's files gave none).
    """
    comps = []
    for c in data.get("components") or []:
        x0, y0, x1, y1 = c["b"]
        comps.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1), c["n"], c.get("s", "t")))
    ctree = STRtree([shapely.box(c[0] - 0.05, c[1] - 0.05, c[2] + 0.05, c[3] + 0.05) for c in comps]) if comps else None

    def part_at(x, y, side=None):
        """The smallest part whose box holds the point: the pad's own part, not one it sits under."""
        if ctree is None:
            return ""
        hits = [comps[int(i)] for i in ctree.query(shapely.Point(x, y))]
        hits = [c for c in hits if side is None or c[5] == side]
        return min(hits, key=lambda c: (c[2] - c[0]) * (c[3] - c[1]))[4] if hits else ""

    pins = {}                                           # known pins by 1 mm cell
    for c in data.get("components") or []:
        for p in c.get("pins") or []:
            pins.setdefault((round(p[1]), round(p[2])), []).append((p[1], p[2], p[5], c["n"], p[0]))

    def owner(x, y, side=None):
        """(part, pin) at a pad: from the known pins, or else the part whose box holds it."""
        for gx in (-1, 0, 1):
            for gy in (-1, 0, 1):
                for px, py, pside, part, pin in pins.get((round(x) + gx, round(y) + gy), ()):
                    if abs(px - x) < 0.05 and abs(py - y) < 0.05 and pside == (side or ""):
                        return part, pin
        return part_at(x, y, side), ""

    outer = {l["name"]: l["pads"] for l in data["layers"] if l["name"] in ("top", "bottom")}
    on_hole = {name: set() for name in outer}
    grid = {}                                           # outer pads by 1 mm cell, to find the pad around each hole
    for name, pl in outer.items():
        for i, p in enumerate(pl):
            grid.setdefault((round(p[0]), round(p[1])), []).append((name, i, p))
    out = []
    for hx, hy, d, n in data["holes"]:
        pad = None
        near = [e for gx in (-1, 0, 1) for gy in (-1, 0, 1) for e in grid.get((round(hx) + gx, round(hy) + gy), ())]
        for name, i, (px, py, w, h, _) in near:
            if abs(px - hx) <= max(d / 2, 0.05) and abs(py - hy) <= max(d / 2, 0.05):
                on_hole[name].add(i)
                pad = pad or (w, h)
        w, h = pad or (d, d)
        part, pin = owner(hx, hy)
        out.append({"x": hx, "y": hy, "w": w, "h": h, "drill": d, "net": n, "part": part, "pin": pin,
                    "side": None, "mech": not n and pad is None})
    for name, pl in outer.items():
        side = "t" if name == "top" else "b"
        for i, (px, py, w, h, n) in enumerate(pl):
            if i not in on_hole[name]:
                part, pin = owner(px, py, side)
                out.append({"x": px, "y": py, "w": w, "h": h, "drill": 0, "net": n,
                            "part": part, "pin": pin, "side": side, "mech": False})
    return out


def _canon(name):
    """A net name as the format holds it: upper case, printable ASCII."""
    return "".join(ch if 32 < ord(ch) < 127 else "?" for ch in name.upper().replace(" ", "_"))


def _alias(i):
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    s = ""
    for _ in range(4):
        s = digits[i % 36] + s
        i //= 36
    return "M" + s


def write(data, title, copper_layers=0):
    """An IPC-D-356A netlist of a board's published data (the viewer's geometry file), as text."""
    def du(v):                                          # mm to 0.0001 inch, within the field's range
        return max(-999999, min(999999, round(v / INCH)))

    def size(v):
        return max(0, min(9999, round(v / INCH)))

    names = {int(k): v for k, v in (data.get("names") or {}).items()}
    layer_names = [l["name"] for l in data["layers"]]
    bottom_access = max(copper_layers or len(layer_names), 2)

    # net names: given ones first, the rest numbered; anything that does not fit 14 characters gets an alias
    used, canon, alias_lines = set(), {}, []
    for n in sorted({p[4] for l in data["layers"] for p in l["pads"]} | {h[3] for h in data["holes"]} - {0}):
        if not n:
            continue
        want = names.get(n) or f"NET{n}"
        c = _canon(want)
        if len(c) <= 14 and c not in used and c != "N/C":
            canon[n] = c
        else:
            i = 0
            while _alias(i) in used:
                i += 1
            canon[n] = _alias(i)
            alias_lines.append(f"P  NNAME{canon[n]:<5.5} {want[-58:]}")
        used.add(canon[n])

    rows = []

    def record(kind, n, ref, pin, drill, plated, access, x, y, w, h):
        net = canon.get(n, "N/C") if n else "N/C"
        # without a pin number (or with one too long for the field) column 27 and the pin stay blank
        # and 'M' marks the record, as for vias
        line = f"{kind}{net:<14.14}   {ref[:6]:<6.6}" + (f"-{pin:<4} " if 0 < len(pin) <= 4 else f"{'':<5}M")
        line += f"D{min(9999, round(drill / INCH)):04d}{'P' if plated else 'U'}" if drill else "      "
        # S: the sides the tester cannot reach; a top pad cannot be probed from below, and the other way round
        mask = 0 if kind != "327" else 2 if access == 1 else 1
        line += f"A{access:02d}X{du(x):+07d}Y{du(-y):+07d}X{size(w):04d}Y{size(h):04d}R000 S{mask}"
        rows.append((net, f"{line:<80}"))

    for f in features(data):
        if f["drill"]:
            if f["mech"]:
                record("367", 0, "", "", f["drill"], False, 0, f["x"], f["y"], f["w"], f["h"])   # a mounting or tooling hole
            else:
                record("317", f["net"], f["part"] or "VIA", f["pin"], f["drill"], True, 0, f["x"], f["y"], f["w"], f["h"])
        else:
            record("327", f["net"], f["part"], f["pin"], 0, True, 1 if f["side"] == "t" else bottom_access,
                   f["x"], f["y"], f["w"], f["h"])

    rows.sort(key=lambda r: r[0])
    head = ["C  IPC-D-356A netlist written by Locator2",
            "C  Where a pin number is not known, the pad carries its part only.",
            f"P  JOB   {_canon(title)[:60]}", "P  CODE  00", "P  UNITS CUST 0", "P  VER   IPC-D-356A",
            "P  IMAGE PRIMARY", *alias_lines]
    return "\n".join([f"{l:<80.80}" for l in head] + [r for _, r in rows] + ["999"]) + "\n"

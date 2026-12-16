#!/usr/bin/env python3
"""Read a KiCad board file (.kicad_pcb) for Locator2.

The copper is rebuilt from the board file itself: tracks, vias, pads, filled
zones and copper graphics. No Gerber export and no KiCad installation is
needed. Net names and components come from the same file.

Coordinates are returned in mm with y pointing up, like a Gerber file, except
for the silkscreen, which is returned as ready-made drawing instructions.
"""
import math
import re

import shapely
from shapely.affinity import rotate, translate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

ARC_ERR = 0.01      # mm, max deviation when flattening arcs
QUAD_SEGS = 8       # segments per quarter circle for round shapes
TOKEN = re.compile(r'\(|\)|"(?:\\.|[^"\\])*"|[^\s()]+')


class KicadError(Exception):
    pass


def parse(text):
    """Parse an s-expression into nested lists of strings."""
    root, stack = None, []
    for m in TOKEN.finditer(text):
        t = m.group()
        if t == "(":
            node = []
            if stack:
                stack[-1].append(node)
            stack.append(node)
        elif t == ")":
            if not stack:
                raise KicadError("unbalanced brackets")
            root = stack.pop()
        elif stack:
            if t[0] == '"':
                t = re.sub(r"\\(.)", r"\1", t[1:-1])
            stack[-1].append(t)
    if stack or root is None:
        raise KicadError("file is cut short")
    return root


def child(node, tag):
    return next((c for c in node if isinstance(c, list) and c and c[0] == tag), None)


def children(node, *tags):
    return [c for c in node if isinstance(c, list) and c and c[0] in tags]


def num(node, i=1, default=0.0):
    try:
        return float(node[i])
    except (IndexError, TypeError, ValueError):
        return default


def xy(node):
    return (num(node, 1), num(node, 2)) if node else (0.0, 0.0)


def layer_name(kicad_name):
    """'F.Cu' -> 'top', 'B.Cu' -> 'bottom', 'In2.Cu' -> 'inner2', anything else -> None."""
    if kicad_name == "F.Cu":
        return "top"
    if kicad_name == "B.Cu":
        return "bottom"
    m = re.fullmatch(r"In(\d+)\.Cu", kicad_name)
    if m:
        return f"inner{m.group(1)}"
    m = re.fullmatch(r"Inner(\d+)\.Cu", kicad_name)        # KiCad 4 and 5
    return f"inner{m.group(1)}" if m else None


def spin(pt, angle):
    """Rotate a point the way KiCad does (degrees, y pointing down)."""
    a = math.radians(angle)
    c, s = math.cos(a), math.sin(a)
    return (pt[0] * c + pt[1] * s, -pt[0] * s + pt[1] * c)


def arc_points(start, mid, end):
    """Flatten the arc through three points."""
    (x1, y1), (x2, y2), (x3, y3) = start, mid, end
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-9:
        return [start, end]
    ux = ((x1 * x1 + y1 * y1) * (y2 - y3) + (x2 * x2 + y2 * y2) * (y3 - y1) + (x3 * x3 + y3 * y3) * (y1 - y2)) / d
    uy = ((x1 * x1 + y1 * y1) * (x3 - x2) + (x2 * x2 + y2 * y2) * (x1 - x3) + (x3 * x3 + y3 * y3) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1, a2, a3 = (math.atan2(y - uy, x - ux) for x, y in (start, mid, end))
    two_pi = 2 * math.pi
    sweep = (a3 - a1) % two_pi
    if (a2 - a1) % two_pi > sweep:          # the middle point is on the other way round
        sweep -= two_pi
    return sweep_points(ux, uy, r, a1, sweep, start, end)


def sweep_points(cx, cy, r, a1, sweep, start=None, end=None):
    step = 2 * math.acos(max(0.0, 1 - ARC_ERR / r)) if r > ARC_ERR else math.pi / 4
    n = max(2, int(abs(sweep) / step) + 1)
    pts = [(cx + r * math.cos(a1 + sweep * i / n), cy + r * math.sin(a1 + sweep * i / n)) for i in range(n + 1)]
    if start is not None:
        pts[0], pts[-1] = start, end
    return pts


def poly_points(pts_node):
    """The corner list of a (pts ...) node; arcs inside it are flattened."""
    out = []
    for c in pts_node or []:
        if not isinstance(c, list) or not c:
            continue
        if c[0] == "xy":
            out.append(xy(c))
        elif c[0] == "arc":
            out += arc_points(xy(child(c, "start")), xy(child(c, "mid")), xy(child(c, "end")))
    return out


def stroke_width(g):
    s = child(g, "stroke")
    w = child(s, "width") if s else child(g, "width")
    return num(w) if w else 0.0


def is_filled(g):
    f = child(g, "fill")
    if not f or len(f) < 2:
        return False
    v = f[1]
    if isinstance(v, list):                 # (fill (type solid))
        v = v[1] if len(v) > 1 else "none"
    return v in ("solid", "yes", "hatch", "reverse_hatch", "cross_hatch")


def graphic_path(g):
    """Points of a drawn item, with the kind of shape: ('line' | 'ring' | 'circle', points or (centre, radius))."""
    kind = g[0].split("_", 1)[-1]
    if kind == "line":
        return "line", [xy(child(g, "start")), xy(child(g, "end"))]
    if kind == "rect":
        (x1, y1), (x2, y2) = xy(child(g, "start")), xy(child(g, "end"))
        return "ring", [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if kind == "poly":
        return "ring", poly_points(child(g, "pts"))
    if kind == "circle":
        c, e = xy(child(g, "center")), xy(child(g, "end"))
        return "circle", (c, math.hypot(e[0] - c[0], e[1] - c[1]))
    if kind == "arc":
        mid = child(g, "mid")
        if mid:
            return "line", arc_points(xy(child(g, "start")), xy(mid), xy(child(g, "end")))
        ang = child(g, "angle")             # KiCad 5: start is the centre, end the first point
        if ang:
            c, e = xy(child(g, "start")), xy(child(g, "end"))
            r = math.hypot(e[0] - c[0], e[1] - c[1])
            return "line", sweep_points(c[0], c[1], r, math.atan2(e[1] - c[1], e[0] - c[0]), math.radians(num(ang)))
    if kind == "curve":
        return "line", poly_points(child(g, "pts"))
    return None, None


def graphic_geom(g):
    """A drawn item as copper: a shapely geometry in the item's own coordinates, or None."""
    shape, data = graphic_path(g)
    w = stroke_width(g)
    if shape == "line":
        if len(data) < 2 or w <= 0:
            return None
        return LineString(data).buffer(w / 2, quad_segs=QUAD_SEGS)
    if shape == "circle":
        c, r = data
        if r <= 0:
            return None
        if is_filled(g):
            return Point(c).buffer(r + w / 2, quad_segs=QUAD_SEGS * 2)
        return Point(c).buffer(r, quad_segs=QUAD_SEGS * 2).exterior.buffer(w / 2, quad_segs=QUAD_SEGS) if w > 0 else None
    if shape == "ring":
        if len(data) < 3:
            return None
        ring = Polygon(data)
        # a polygon is always solid copper; a rectangle only when it is filled
        solid = is_filled(g) or g[0].endswith("poly")
        if solid:
            if not ring.is_valid:
                ring = ring.buffer(0)
            return ring.buffer(w / 2, quad_segs=QUAD_SEGS) if w > 0 else ring
        return LineString(data + data[:1]).buffer(w / 2, quad_segs=QUAD_SEGS) if w > 0 else None
    return None


def place(g, pos, angle):
    """Move a shape drawn in footprint coordinates onto the board."""
    if angle:
        g = rotate(g, -angle, origin=(0, 0))
    return translate(g, pos[0], pos[1])


def pad_shape(pad):
    """The copper of a pad around its own origin, not yet rotated."""
    size = child(pad, "size")
    w, h = num(size, 1), num(size, 2)
    if w <= 0 or h <= 0:
        return None
    kind = pad[3] if len(pad) > 3 and isinstance(pad[3], str) else "rect"
    if kind == "circle":
        g = Point(0, 0).buffer(w / 2, quad_segs=QUAD_SEGS * 2)
    elif kind == "oval":
        r = min(w, h) / 2
        d = (max(w, h) - 2 * r) / 2
        line = LineString([(-d, 0), (d, 0)] if w >= h else [(0, -d), (0, d)])
        g = line.buffer(r, quad_segs=QUAD_SEGS * 2) if d > 0 else Point(0, 0).buffer(r, quad_segs=QUAD_SEGS * 2)
    elif kind == "roundrect":
        r = min(num(child(pad, "roundrect_rratio"), 1, 0.25) * min(w, h), min(w, h) / 2)
        if r > 0 and w - 2 * r > 1e-6 and h - 2 * r > 1e-6:
            g = box(-w / 2 + r, -h / 2 + r, w / 2 - r, h / 2 - r).buffer(r, quad_segs=QUAD_SEGS)
        elif r > 0:
            g = pad_shape(pad[:3] + ["oval"] + pad[4:])
        else:
            g = box(-w / 2, -h / 2, w / 2, h / 2)
    elif kind == "custom":
        opts = child(pad, "options")
        anchor = child(opts, "anchor") if opts else None
        parts = [box(-w / 2, -h / 2, w / 2, h / 2) if anchor and anchor[1] == "rect"
                 else Point(0, 0).buffer(w / 2, quad_segs=QUAD_SEGS * 2)]
        for prim in child(pad, "primitives") or []:
            if isinstance(prim, list) and prim and prim[0].startswith("gr_"):
                p = graphic_geom(prim)
                if p is not None and not p.is_empty:
                    parts.append(p)
        g = unary_union(parts)
    else:                                   # rect, trapezoid, chamfered rect
        g = box(-w / 2, -h / 2, w / 2, h / 2)
    drill = child(pad, "drill")
    off = child(drill, "offset") if drill else None
    if off:
        g = translate(g, num(off, 1), num(off, 2))
    return g


def pad_layers(pad, copper):
    """The copper layers a pad is on, as indices into the board's copper layer list."""
    out = []
    for name in (child(pad, "layers") or [])[1:]:
        if not isinstance(name, str) or not name.endswith(".Cu"):
            continue
        if name == "*.Cu":
            return list(range(len(copper)))
        if name == "F&B.Cu":
            out += [i for i, k in enumerate(copper) if k in ("F.Cu", "B.Cu")]
        elif name in copper:
            out.append(copper.index(name))
    return sorted(set(out))


def flip(g):
    return shapely.transform(g, lambda a: a * [1, -1])


def polygons(g):
    return [p for p in shapely.get_parts(g) if p.geom_type == "Polygon" and not p.is_empty]


class Silk:
    """Silkscreen drawing instructions for one side, in the form the viewer expects."""
    def __init__(self):
        self.strokes, self.fills = {}, []

    @staticmethod
    def path(pts, close=False):
        return "M" + "L".join(f"{x:.2f} {y:.2f}" for x, y in pts) + ("Z" if close else "")

    def add(self, g, pos=(0, 0), angle=0):
        shape, data = graphic_path(g)
        if shape is None:
            return
        w = round(stroke_width(g), 3)
        if shape == "circle":
            (cx, cy), r = data
            data = sweep_points(cx, cy, r, 0, 2 * math.pi) if r > 0 else []
            shape = "ring"
        if len(data) < 2:
            return
        pts = [(pos[0] + p[0], pos[1] + p[1]) for p in (spin(p, angle) if angle else p for p in data)]
        if shape == "ring" and (is_filled(g) or g[0].endswith("poly")) and len(pts) >= 3:
            self.fills.append(self.path(pts, True))
        if w > 0:
            self.strokes.setdefault(w, []).append(self.path(pts, shape == "ring"))

    def result(self):
        return {"strokes": [[w, "".join(d)] for w, d in sorted(self.strokes.items())], "fills": "".join(self.fills)}


def read(path):
    """Read a .kicad_pcb file.

    Returns a dict with
      layers      [(name, [copper shapes], [pad and via shapes])] in stack order, top first
      holes       [(x, y, diameter)]
      outline     [[x1, y1, x2, y2]]
      silk        {"top": {...}, "bottom": {...}} drawing instructions, sides without silkscreen left out
      pads        like lay6.read: x y layer tht label comp outline r
      components  {id: {name value package side box pos}}
      unfilled    number of copper zones that were saved without their fill
    """
    with open(path, encoding="utf-8", errors="replace") as fh:
        root = parse(fh.read())
    if not root or root[0] != "kicad_pcb":
        raise KicadError("not a KiCad board file")
    version = int(num(child(root, "version"), 1, 0))

    copper = [l[1] for l in (child(root, "layers") or [])[1:]
              if isinstance(l, list) and len(l) > 1 and layer_name(l[1])]
    order = {"top": (0, 0), "bottom": (2, 0)}
    copper.sort(key=lambda k: order.get(layer_name(k), (1, int(re.sub(r"\D", "", k) or 0))))
    if not copper:
        raise KicadError("the board file lists no copper layers")
    shapes = [[] for _ in copper]
    flashes = [[] for _ in copper]
    net_names = {n[1]: n[2] for n in children(root, "net") if len(n) > 2}
    holes, outline, pads, components = [], [], [], {}
    silk = {"top": Silk(), "bottom": Silk()}
    silk_of = {"F.SilkS": "top", "B.SilkS": "bottom", "F.Silkscreen": "top", "B.Silkscreen": "bottom"}

    def net_label(node):
        n = child(node, "net")
        if not n or len(n) < 2:
            return ""
        name = n[2] if len(n) > 2 else net_names.get(n[1], "" if n[1].lstrip("-").isdigit() else n[1])
        return "" if name.startswith("unconnected-") else name

    def item_layers(g):
        l = child(g, "layer")
        if l:
            return [x for x in l[1:] if isinstance(x, str)]
        return [x for x in (child(g, "layers") or [])[1:] if isinstance(x, str)]

    def drawn(g, pos=(0, 0), angle=0):
        """A graphic item on the board or in a footprint: copper, board outline or silkscreen."""
        for lname in item_layers(g):
            if lname in copper:
                geom = graphic_geom(g)
                if geom is not None and not geom.is_empty:
                    shapes[copper.index(lname)].append(place(geom, pos, angle))
            elif lname == "Edge.Cuts":
                shape, data = graphic_path(g)
                if shape == "circle":
                    (cx, cy), r = data
                    data, shape = sweep_points(cx, cy, r, 0, 2 * math.pi), "line"
                if not data or len(data) < 2:
                    continue
                pts = [(pos[0] + p[0], pos[1] + p[1]) for p in (spin(p, angle) if angle else p for p in data)]
                if shape == "ring":
                    pts.append(pts[0])
                outline.extend([round(a[0], 3), round(-a[1], 3), round(b[0], 3), round(-b[1], 3)]
                               for a, b in zip(pts, pts[1:]))
            elif lname in silk_of:
                silk[silk_of[lname]].add(g, pos, angle)

    GRAPHICS = ("line", "rect", "poly", "circle", "arc", "curve")
    for g in children(root, *("gr_" + k for k in GRAPHICS)):
        drawn(g)

    # Tracks
    for seg in children(root, "segment"):
        lname = (child(seg, "layer") or [None, None])[1]
        w = num(child(seg, "width"))
        if lname in copper and w > 0:
            a, b = xy(child(seg, "start")), xy(child(seg, "end"))
            g = Point(a).buffer(w / 2, quad_segs=QUAD_SEGS) if a == b else LineString([a, b]).buffer(w / 2, quad_segs=QUAD_SEGS)
            shapes[copper.index(lname)].append(g)
    for arc in children(root, "arc"):
        lname = (child(arc, "layer") or [None, None])[1]
        w = num(child(arc, "width"))
        if lname in copper and w > 0 and child(arc, "mid"):
            pts = arc_points(xy(child(arc, "start")), xy(child(arc, "mid")), xy(child(arc, "end")))
            shapes[copper.index(lname)].append(LineString(pts).buffer(w / 2, quad_segs=QUAD_SEGS))

    # Vias: copper on every layer from the first to the last one they connect
    for via in children(root, "via"):
        pos, size, drill = xy(child(via, "at")), num(child(via, "size")), num(child(via, "drill"))
        span = [copper.index(l) for l in item_layers(via) if l in copper]
        if size <= 0 or not span:
            continue
        g = Point(pos).buffer(size / 2, quad_segs=QUAD_SEGS * 2)
        for li in range(min(span), max(span) + 1):
            shapes[li].append(g)
            flashes[li].append(g)
        if drill > 0:
            holes.append((pos[0], -pos[1], drill))

    # Filled zones. The fill is stored in the file; a board saved with unfilled zones has none.
    unfilled = 0
    for zone in children(root, "zone"):
        zl = item_layers(zone)
        if not child(zone, "filled_polygon") and not child(zone, "keepout") and any(l.endswith(".Cu") for l in zl):
            unfilled += 1
        grow = num(child(zone, "min_thickness")) / 2 if 0 < version < 20200000 else 0     # KiCad 5 outlines its fill
        for fp in children(zone, "filled_polygon"):
            lname = (child(fp, "layer") or [None, zl[0] if zl else None])[1]
            pts = poly_points(child(fp, "pts"))
            if lname not in copper or len(pts) < 3:
                continue
            g = Polygon(pts)
            if not g.is_valid:
                g = g.buffer(0)
            if grow:
                g = g.buffer(grow, quad_segs=2)
            if not g.is_empty:
                shapes[copper.index(lname)].append(g)

    # Footprints: pads, their drawings, and the component itself
    for fi, fp in enumerate(children(root, "footprint", "module"), 1):
        at = child(fp, "at")
        fpos, fang = xy(at), num(at, 3)
        back = (child(fp, "layer") or [None, "F.Cu"])[1] == "B.Cu"
        props = {p[1]: p[2] for p in children(fp, "property") if len(p) > 2 and isinstance(p[2], str)}
        for t in children(fp, "fp_text"):       # KiCad 7 and older
            if len(t) > 2 and t[1] in ("reference", "value") and isinstance(t[2], str):
                props.setdefault(t[1].capitalize(), t[2])
        ref = props.get("Reference", "").strip()
        package = fp[1].split(":")[-1] if len(fp) > 1 and isinstance(fp[1], str) else ""
        comp = {"name": "" if ref.startswith("REF**") else ref, "value": props.get("Value", "").strip(),
                "package": package, "side": "bottom" if back else "top", "box": None,
                "pos": (fpos[0], -fpos[1])}
        components[fi] = comp
        for g in children(fp, *("fp_" + k for k in GRAPHICS)):
            drawn(g, fpos, fang)
        for pad in children(fp, "pad"):
            pat = child(pad, "at")
            rel = spin(xy(pat), fang)
            pos = (fpos[0] + rel[0], fpos[1] + rel[1])
            ptype = pad[2] if len(pad) > 2 else ""
            drill = child(pad, "drill")
            if drill and ptype in ("thru_hole", "np_thru_hole"):
                sizes = [float(v) for v in drill[1:] if isinstance(v, str) and re.fullmatch(r"[\d.]+", v)]
                if sizes and min(sizes) > 0:
                    holes.append((pos[0], -pos[1], min(sizes)))      # a slot counts as its narrow width
            on = pad_layers(pad, copper)
            local = pad_shape(pad) if on else None
            if local is None or local.is_empty:
                continue
            g = place(local, pos, num(pat, 3))
            if not g.is_valid:
                g = g.buffer(0)
            for li in on:
                shapes[li].append(g)
                flashes[li].append(g)
            up = flip(g)
            tht = ptype == "thru_hole"
            b = up.bounds
            pads.append({"x": pos[0], "y": -pos[1], "tht": tht, "label": net_label(pad), "comp": fi,
                         "pin": pad[1].strip() if len(pad) > 1 and isinstance(pad[1], str) else "",
                         "layer": "top" if tht else layer_name(copper[on[0]]),
                         "outline": list(polygons(up)[0].exterior.coords) if polygons(up) else [],
                         "r": max(b[2] - b[0], b[3] - b[1]) / 2})
            cb = comp["box"]
            comp["box"] = b if cb is None else (min(cb[0], b[0]), min(cb[1], b[1]), max(cb[2], b[2]), max(cb[3], b[3]))

    layers = []
    for li, k in enumerate(copper):
        layers.append((layer_name(k), [flip(g) for g in shapes[li]],
                       [p for g in flashes[li] for p in polygons(flip(g))]))
    out_silk = {side: s.result() for side, s in silk.items() if s.strokes or s.fills}
    return {"layers": layers, "holes": holes, "outline": outline, "silk": out_silk,
            "pads": pads, "components": components, "version": version, "unfilled": unfilled}

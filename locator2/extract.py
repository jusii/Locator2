#!/usr/bin/env python3
"""Extract copper islands and nets from a Gerber + Excellon set.

Usage: python -m locator2.extract <gerber-dir> <out.json[.gz]>

No netlist is needed: copper that touches on a layer is one island, and
every drilled hole joins the islands it passes through on all layers.
"""
import collections
import gzip
import json
import math
import re
import struct
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon, box
from shapely.affinity import rotate
from shapely.ops import unary_union
from shapely.strtree import STRtree

from gerbonara import ExcellonFile, GerberFile
from gerbonara import graphic_objects as go
from gerbonara import graphic_primitives as gp
from gerbonara.utils import approximate_arc

from . import boardview, ipc356, kicad, lay6, overrides, picture, pnp, thumb

warnings.filterwarnings("ignore", category=SyntaxWarning)

ARC_ERR = 0.01      # mm, max deviation when flattening arcs
QUAD_SEGS = 8       # segments per quarter circle for round shapes
DRILL_EXT = (".drl", ".xln", ".exc", ".drd")
MAYBE_DRILL_EXT = (".ncd", ".nc", ".txt", ".xnc", ".tap", ".drd")      # drill files by their contents (PADS, Eagle, Altium)


def is_drill(path):
    """An Excellon drill file. PADS calls its drill drawing .drd (a Gerber) and the drill file .ncd,
    Eagle and Altium write .txt: so the extensions that are not certain are told apart by the contents."""
    ext = path.suffix.lower()
    if ext not in DRILL_EXT and ext not in MAYBE_DRILL_EXT:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(4096).decode("latin-1")
    except OSError:
        return False
    if re.search(r"%FS|%MO|^G04|^\*", head, re.M):      # a Gerber file: a drill drawing, not the holes
        return False
    return ext in DRILL_EXT or bool(re.search(r"^\s*(M48|T\d+C[\d.])", head, re.M))
LAYER_PATTERNS = [      # (regex on lower-case file name, layer name or None for inner + group 1)
    (r"copper[_-]?top|f[_.]cu|\.gtl$|\.cmp$|top[_-]?copper|top[_-]?layer|top[_-]?signal|\.top$", "top"),
    (r"copper[_-]?bottom|b[_.]cu|\.gbl$|\.sol$|bottom[_-]?copper|bottom[_-]?layer|bottom[_-]?signal|\.bot$", "bottom"),
    (r"copper[_-]?inner[_-]?(\d+)|in(?:ner)?[_-]?(\d+)[_.]cu|\.g(\d+)$|\.gp?(\d+)$|inner[_-]?(?:layer)?[_-]?(\d+)"
     r"|(?:^|[_.-])in(\d+)\.\w+$|\.in(\d+)$", None),          # .in2: PADS
    # An inner plane named after its supply, e.g. board_GND.gbr: numbered after the other inner layers.
    (r"(?:^|[_.-])(?:gnd|ground|vcc|vdd|pwr|power|plane)(?:_(?:ovv|vcc|gnd|plane))?\.(?:gbr|gbx|ger|art|pho)$", "plane"),
]


def classify(filename):
    """Return 'top', 'bottom', 'innerN', 'plane' (an inner layer without a number) or None for a file name."""
    n = filename.lower().replace(" ", "_")
    if n.endswith(DRILL_EXT) or silk_side(n) or re.search(r"mask|paste|outline|silk", n):
        return None
    for pat, name in LAYER_PATTERNS:
        m = re.search(pat, n)
        if m:
            return name or "inner" + next(g for g in m.groups() if g)
    return None


def read_holes(ex):
    out = []
    for o in ex.objects:
        if not hasattr(o, "x"):
            continue        # routed slots: not handled yet
        diameter = o.aperture.unit.convert_to("mm", o.aperture.diameter)   # converted() leaves the tool size alone
        o = o.converted("mm")
        out.append((o.x, o.y, diameter))
    return out


def open_drill(path, pad_layers):
    """The holes of an Excellon file as (x, y, diameter) in mm.

    A file without a header (PADS .ncd: tools defined among the holes) does not say its units or number
    format, and may use another origin than the Gerbers: the usual formats are tried, each shifted onto
    the copper pads, and the one that puts most holes on a pad is taken."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            holes = read_holes(ExcellonFile.open(path))
        if holes:
            return holes
    except Exception:
        pass
    from gerbonara.cam import FileSettings
    from gerbonara.utils import MM, Inch
    pads = [(c.x, c.y) for shapes in pad_layers for g in shapes if g is not None and not g.is_empty for c in [g.centroid]]
    text = path.read_text(encoding="latin-1").replace("\r", "")
    tools, body = {}, []
    for line in text.splitlines():
        m = re.match(r"\s*T(\d+)C([\d.]+)", line)
        if m:
            tools[m.group(1)] = m.group(2)
            body.append(f"T{m.group(1)}")
        elif line.strip() not in ("%", "M48"):
            body.append(line)
    text = "\n".join(["M48", *[f"T{t}C{d}" for t, d in tools.items()], "%", *body]) + "\n"
    best = None
    for unit, fmt in ((Inch, (2, 4)), (Inch, (3, 3)), (MM, (3, 3)), (MM, (4, 2)), (Inch, (2, 3))):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                holes = read_holes(ExcellonFile.from_string(text, filename=str(path),
                                                            settings=FileSettings(unit=unit, number_format=fmt)))
        except Exception:
            continue
        if not holes or not pads:
            continue
        dx, dy, matched = align_offset([(x, y) for x, y, _ in holes], pads, tol=0.1)
        if best is None or matched > best[0]:
            best = (matched, [(x + dx, y + dy, d) for x, y, d in holes])
    if best is None or best[0] < 0.5:
        raise ValueError(f"{path.name}: a drill file without a header, whose holes match no copper")
    return best[1]


def prim_to_geom(p):
    """Convert one gerbonara primitive (mm) to a shapely geometry."""
    if isinstance(p, gp.Circle):
        return Point(p.x, p.y).buffer(p.r, quad_segs=QUAD_SEGS) if p.r > 0 else None
    if isinstance(p, gp.Rectangle):
        g = box(p.x - p.w / 2, p.y - p.h / 2, p.x + p.w / 2, p.y + p.h / 2)
        if p.rotation:
            g = rotate(g, p.rotation, origin=(p.x, p.y), use_radians=True)
        return g
    if isinstance(p, gp.Line):
        if p.width <= 0:
            return None
        if p.x1 == p.x2 and p.y1 == p.y2:
            return Point(p.x1, p.y1).buffer(p.width / 2, quad_segs=QUAD_SEGS)
        return LineString([(p.x1, p.y1), (p.x2, p.y2)]).buffer(p.width / 2, quad_segs=QUAD_SEGS)
    if isinstance(p, gp.Arc):
        p = p.to_arc_poly()
    if isinstance(p, gp.ArcPoly):
        if p.arc_centers and any(p.arc_centers):
            p = p.approximate_arcs(max_error=ARC_ERR)
        if len(p.outline) < 3:
            return None
        g = Polygon(p.outline)
        if not g.is_valid:
            g = g.buffer(0)
        return g if not g.is_empty else None
    raise TypeError(f"unhandled primitive {type(p).__name__}")


SLIVER_WIDTH = 0.03     # mm: a region thinner than this on average is no copper anyone could etch


def is_sliver(g):
    """A filled region with next to no width, e.g. the seam of a plane outline that was not closed exactly.
    Its mean width is twice its area over its perimeter; real copper is ten times wider."""
    return g.length > 0 and 2 * g.area / g.length < SLIVER_WIDTH


def layer_copper(path):
    """Return the final copper of a layer as a list of island polygons, and its pad shapes.

    Gerber polarity is order dependent (dark adds, clear removes), so
    consecutive objects of the same polarity are merged as a run and the
    runs are applied in file order.
    """
    gf = GerberFile.open(path)
    copper = None
    run, run_dark = [], True

    def flush():
        nonlocal copper, run
        if not run:
            return
        merged = unary_union(run)
        run = []
        if run_dark:
            copper = merged if copper is None else copper.union(merged)
        elif copper is not None:
            copper = copper.difference(merged)

    flashes = []                # pad shapes: what a flash (D03) puts down, as opposed to drawn traces
    slivers = 0
    for obj in gf.objects:
        shapes = []
        for p in obj.to_primitives("mm"):
            g = prim_to_geom(p)
            if g is None:
                continue
            if p.polarity_dark and isinstance(p, gp.ArcPoly) and is_sliver(g):
                slivers += 1        # a hair of a region left by a conversion: it would short whatever it crosses
                continue
            if p.polarity_dark != run_dark:
                flush()
                run_dark = p.polarity_dark
            run.append(g)
            if p.polarity_dark:
                shapes.append(g)
        if shapes and isinstance(obj, go.Flash):
            flashes.append(shapes[0] if len(shapes) == 1 else unary_union(shapes))
    flush()
    if slivers:
        print(f"  {Path(path).name}: {slivers} sliver region(s) left out", file=sys.stderr)
    if copper is None or copper.is_empty:
        return [], []
    polys = [g for g in shapely.get_parts(copper) if g.geom_type == "Polygon" and g.area > 1e-6]
    return polys, [g for g in flashes if g.geom_type == "Polygon"]


def ring_path(coords):
    pts = [f"{x:.3f} {-y:.3f}" for x, y in coords[:-1]]
    return "M" + "L".join(pts) + "Z"


def poly_path(poly):
    return ring_path(poly.exterior.coords) + "".join(ring_path(r.coords) for r in poly.interiors)


POUR_WIDTH = 5.0    # mm: copper this wide in both directions is a pour, not a trace or a pad
POUR_AREA = 5.0     # mm2 of such copper an island needs before it counts as a pour


def is_pour(poly):
    """True for a copper pour or plane: an island with an area no trace or pad would have."""
    if poly.area < POUR_WIDTH * POUR_WIDTH:
        return False
    # Shrink the outline, then take away the holes grown by as much: the same copper as shrinking
    # the island itself, but that takes minutes and many GB for a meshed plane with thousands of holes.
    left = Polygon(poly.exterior).buffer(-POUR_WIDTH / 2, quad_segs=2)
    if poly.interiors and not left.is_empty:
        grown = shapely.buffer(shapely.polygons(list(poly.interiors)), POUR_WIDTH / 2, quad_segs=2)
        left = left.difference(unary_union(grown))
    return left.area > POUR_AREA


class DSU:
    def __init__(self, n):
        self.p = list(range(n))

    def find(self, a):
        while self.p[a] != a:
            self.p[a] = self.p[self.p[a]]
            a = self.p[a]
        return a

    def union(self, a, b):
        a, b = self.find(a), self.find(b)
        if a != b:
            self.p[b] = a


def align_offset(pads, holes, tol=0.05):
    """Find the (dx, dy) that puts the layout's through-hole pads onto the drill holes.

    Returns (dx, dy, fraction of pads that then sit on a hole). A sample of
    pads votes for every pad-to-hole offset; the true shift wins by a wide margin.
    """
    if not pads or not holes:
        return 0.0, 0.0, 1.0
    P, H = np.array(pads), np.array(holes)
    sample = P[np.linspace(0, len(P) - 1, min(len(P), 150)).astype(int)]
    diffs = (H[None, :, :] - sample[:, None, :]).reshape(-1, 2)
    keys, counts = np.unique(np.round(diffs / tol).astype(np.int64), axis=0, return_counts=True)
    best = keys[counts.argmax()] * tol
    near = np.abs(diffs - best).max(axis=1) <= tol * 1.5
    dx, dy = np.median(diffs[near], axis=0)
    tree = STRtree([Point(x, y) for x, y in H])
    moved = [Point(x + dx, y + dy) for x, y in P]
    _, dist = tree.query_nearest(moved, return_distance=True, all_matches=False)
    return float(dx), float(dy), float((np.asarray(dist) <= tol * 2).mean())


SILK_PATTERNS = [
    (r"silk(?:screen)?[_-]?top|f[_.]silk|\.gto$|top[_-]?silk|\.plc$|\.sst$", "top"),       # .sst/.ssb: PADS
    (r"silk(?:screen)?[_-]?bot|b[_.]silk|\.gbo$|bottom[_-]?silk|\.pls$|\.ssb$", "bottom"),
]


def component_entry(c, box, dx, dy, approx):
    """One component for the viewer: n=name v=value p=package s=side b=box (screen axes) a=approximate."""
    e = {"n": c["name"], "v": c["value"], "p": c["package"], "s": "b" if c["side"] == "bottom" else "t",
         "b": [round(box[0] + dx, 2), round(-(box[3] + dy), 2), round(box[2] + dx, 2), round(-(box[1] + dy), 2)]}
    if approx:
        e["a"] = 1
    return e


MASK_PATTERNS = [
    (r"(?:solder)?mask[_-]?top|f[_.]mask|\.gts$|top[_-]?(?:solder)?mask|\.stc$|\.smt$", "top"),        # .smt/.smb: PADS
    (r"(?:solder)?mask[_-]?bot|b[_.]mask|\.gbs$|bottom[_-]?(?:solder)?mask|\.sts$|\.smb$", "bottom"),
]


def mask_side(filename):
    n = filename.lower().replace(" ", "_")
    if re.search(r"smd[_-]?mask|paste|stencil|\.gtp$|\.gbp$", n):     # paste stencil (Sprint Layout: "SMD mask")
        return None
    return next((side for pat, side in MASK_PATTERNS if re.search(pat, n)), None)


def silk_side(filename):
    n = filename.lower().replace(" ", "_")
    return next((side for pat, side in SILK_PATTERNS if re.search(pat, n)), None)


def silk_layer(path):
    """Silkscreen as drawing instructions, not merged copper: stroked lines grouped by pen width, plus filled shapes."""
    def pt(x, y):
        return f"{x:.2f} {-y:.2f}"

    strokes, fills, last = {}, [], {}
    for obj in GerberFile.open(path).objects:
        for p in obj.to_primitives("mm"):
            if not p.polarity_dark:
                continue
            if isinstance(p, gp.Arc):
                w = round(p.width, 3)
                pts = approximate_arc(p.cx, p.cy, p.x1, p.y1, p.x2, p.y2, p.clockwise, max_error=ARC_ERR)
                strokes.setdefault(w, []).append("M" + "L".join(pt(x, y) for x, y in pts))
                last.pop(w, None)
            elif isinstance(p, gp.Line):
                w = round(p.width, 3)
                a, b = pt(p.x1, p.y1), pt(p.x2, p.y2)
                if last.get(w) == a:                    # continues the previous stroke
                    strokes[w].append("L" + b)
                else:
                    strokes.setdefault(w, []).append("M" + a + "L" + b)
                last[w] = b
            elif isinstance(p, gp.Circle):
                if p.r > 0:
                    x, y, r = p.x, -p.y, p.r
                    fills.append(f"M{x - r:.2f} {y:.2f}a{r:.2f} {r:.2f} 0 1 0 {2 * r:.2f} 0a{r:.2f} {r:.2f} 0 1 0 {-2 * r:.2f} 0Z")
            else:
                g = prim_to_geom(p)
                if g is None:
                    continue
                for poly in shapely.get_parts(g.simplify(0.01)):
                    if poly.geom_type == "Polygon" and not poly.is_empty:
                        fills.append("".join("M" + "L".join(pt(x, y) for x, y in ring.coords[:-1]) + "Z"
                                             for ring in [poly.exterior, *poly.interiors]))
    return {"strokes": [[w, "".join(d)] for w, d in sorted(strokes.items()) if w > 0], "fills": "".join(fills)}


def natural_key(text):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def layer_sort_key(name):
    n = name.lower()
    if n == "top":
        return (0, 0)
    if n == "bottom":
        return (2, 0)
    return (1, int(re.sub(r"\D", "", n) or 0))


def pad_list(shapes, net_at):
    """Pad centres, sizes and nets, for the viewer to print net names in when zoomed in: [x, y, w, h, net]."""
    out, seen = [], set()
    for shape in shapes:
        n = net_at(shape)
        if not n:
            continue
        x0, y0, x1, y1 = shape.bounds
        c = shape.centroid if shape.convex_hull.area < shape.area * 1.3 else shape.representative_point()
        key = (round(c.x, 2), round(c.y, 2))
        if key in seen:                     # one pad flashed twice
            continue
        seen.add(key)
        out.append([round(c.x, 3), round(-c.y, 3), round(x1 - x0, 3), round(y1 - y0, 3), n])
    return out


def exposed(shapes, copper):
    """The copper a layer shows where the solder mask is open, as polygons: shapes are the mask
    openings, or the flashed pads when there is no mask file. Clipped to the copper itself."""
    if not shapes or not copper:
        return []
    open_ = unary_union(shapes)
    near = [copper[int(i)] for i in STRtree(copper).query(open_)]
    if not near:
        return []
    bare = open_.intersection(unary_union(near))
    return [g for g in shapely.get_parts(bare) if g.geom_type == "Polygon" and g.area > 1e-6]


def drawn_pads(pads, flashed, bare):
    """Pads made of drawn lines or regions instead of a flash, found with the layout file's help: pads are its
    pads on this layer, flashed the layer's pad shapes, bare the copper in the mask openings. The shape is the
    bare copper there, or the layout file's own outline when that copper is not one pad by itself."""
    flash_tree = STRtree(flashed) if flashed else None
    bare_tree = STRtree(bare) if bare else None
    at, found = {}, []          # at: index in bare -> the pads on it
    for pad in pads:
        pt = Point(pad["x"], pad["y"])
        if flash_tree is not None and any(flashed[int(i)].intersects(pt) for i in flash_tree.query(pt)):
            continue
        hit = None
        if bare_tree is not None:
            hit = next((int(i) for i in bare_tree.query(pt) if bare[int(i)].intersects(pt)), None)
        if hit is None:
            found.append((pad, None))
        elif flash_tree is None or not any(flashed[int(i)].area > bare[hit].area / 4
                                           and bare[hit].intersects(flashed[int(i)].representative_point())
                                           for i in flash_tree.query(bare[hit])):
            at.setdefault(hit, []).append(pad)      # else: a pad of several shapes, one of them flashed, so known already
    for i, own in at.items():
        found += [(pad, bare[i] if len(own) == 1 else None) for pad in own]
    out = []
    for pad, shape in found:
        if shape is None and len(pad["outline"]) >= 3:
            shape = Polygon(pad["outline"])
        if shape is not None and shape.is_valid and not shape.is_empty:
            out.append(shape)
    return out


def main(src, out, silk_out=None, pads_only=False):
    src = Path(src)
    t0 = time.time()

    # A KiCad board file is a complete source by itself: copper, holes, nets and components.
    # A project archive may hold several (backups, panels); the largest is the board.
    kc = None
    kfiles = [f for f in src.iterdir() if f.is_file() and f.suffix.lower() == ".kicad_pcb"]
    if kfiles:
        kfile = max(kfiles, key=lambda f: f.stat().st_size)
        try:
            kc = kicad.read(kfile)
        except (kicad.KicadError, RecursionError, ValueError) as e:
            sys.exit(f"could not read {kfile.name}: {e}")
    elif not any(classify(f.name) for f in src.iterdir() if f.is_file()):
        # No copper files: a boardview alone makes a board of pads, one per pin, joined into nets by name.
        bfiles = [f for f in sorted(src.iterdir()) if f.is_file() and boardview.looks_like(f)]
        if bfiles:
            kfile = bfiles[0]
            try:
                kc = boardview.board(kfile)
            except (boardview.BoardviewError, ValueError) as e:
                sys.exit(f"could not read {kfile.name}: {e}")

    layers = []
    if kc:
        layers = [(name, (shapes, pad_shapes)) for name, shapes, pad_shapes in kc["layers"]]
    else:
        for f in sorted(src.iterdir()):
            name = classify(f.name) if f.is_file() else None
            if name:
                layers.append((name, f))
        planes = [f for name, f in layers if name == "plane"]
        layers = [(name, f) for name, f in layers if name != "plane"]
        n = max((layer_sort_key(name)[1] for name, _ in layers if name.startswith("inner")), default=0)
        layers += [(f"inner{n + i}", f) for i, f in enumerate(planes, 1)]
    layers.sort(key=lambda x: layer_sort_key(x[0]))
    if not layers and picture.find(src):
        # No copper at all, only pictures of the board and a part list: a component locator and nothing more.
        try:
            print(json.dumps(picture.build(src, out)))
        except (ValueError, OSError) as e:
            sys.exit(str(e))
        return
    if not layers:
        sys.exit("no copper layers, KiCad board or board pictures found")

    islands = []        # (layer index, polygon)
    per_layer = []
    flashes = []        # per layer: pad shapes, used for the pads-only output
    for li, (name, f) in enumerate(layers):
        t = time.time()
        if kc:
            copper = unary_union(f[0]) if f[0] else None
            polys = ([g for g in shapely.get_parts(copper) if g.geom_type == "Polygon" and g.area > 1e-6]
                     if copper is not None else [])
            pad_shapes = f[1]
        else:
            polys, pad_shapes = layer_copper(f)
        per_layer.append(polys)
        flashes.append(pad_shapes)
        islands += [(li, p) for p in polys]
        print(f"  {name:8s} {len(polys):6d} islands  {time.time() - t:5.1f}s", file=sys.stderr)

    if not islands:
        sys.exit("the board has no copper")

    offset = [0]
    for polys in per_layer:
        offset.append(offset[-1] + len(polys))
    dsu = DSU(len(islands))

    # Drill holes join every island they touch, on all layers.
    holes = list(kc["holes"]) if kc else []
    for f in sorted(src.iterdir()):
        if kc or not is_drill(f):
            continue
        holes += open_drill(f, flashes)
    trees = [STRtree(polys) if polys else None for polys in per_layer]
    for polys in per_layer:
        for p in polys:
            shapely.prepare(p)      # big plane polygons: makes the hole tests fast
    hole_island = []
    for x, y, d in holes:
        circle = Point(x, y).buffer(d / 2, quad_segs=4)
        first = None
        for li, tree in enumerate(trees):
            if tree is None:
                continue
            for idx in tree.query(circle):
                if not per_layer[li][int(idx)].intersects(circle):
                    continue
                gi = offset[li] + int(idx)
                if first is None:
                    first = gi
                else:
                    dsu.union(first, gi)
        hole_island.append(first)

    # A boardview has no copper between pins: its pins with the same net name are one net.
    for group in (kc.get("joins") or []) if kc else []:
        first = None
        for name, x, y in group:
            li = next((i for i, (n, _) in enumerate(layers) if n == name), None)
            if li is None or trees[li] is None:
                continue
            pt = Point(x, y)
            hit = next((int(i) for i in trees[li].query(pt) if per_layer[li][int(i)].intersects(pt)), None)
            if hit is None:
                continue
            if first is None:
                first = offset[li] + hit
            else:
                dsu.union(first, offset[li] + hit)

    # Number nets: largest copper area first is not meaningful, keep file order.
    net_id = {}
    def net_of(gi):
        r = dsu.find(gi)
        if r not in net_id:
            net_id[r] = len(net_id) + 1
        return net_id[r]

    # Solder mask files, where given: their openings show which copper is bare (pads, untented vias).
    masks = {}
    for f in ([] if kc else sorted(src.iterdir())):
        side = mask_side(f.name) if f.is_file() else None
        if side and side not in masks:
            try:
                masks[side] = layer_copper(f)[0]
            except Exception as e:      # a broken mask file only costs the pad colours
                print(f"  mask {f.name} skipped: {e}", file=sys.stderr)
    bare = {}
    out_layers, nets_at = [], []
    for li, (name, f) in enumerate(layers):
        entries = [{"n": net_of(offset[li] + i),
                    "b": [round(p.bounds[0], 3), round(-p.bounds[3], 3),
                          round(p.bounds[2], 3), round(-p.bounds[1], 3)],
                    "d": poly_path(p)}
                   for i, p in enumerate(per_layer[li])]
        # Pours and planes: the viewer only tints these and lights up the pads in them ("p").
        pours = {i for i, p in enumerate(per_layer[li]) if is_pour(p)}
        if pours:
            inside = collections.defaultdict(list)
            for shape in flashes[li]:
                pt = shape.representative_point()
                hit = next((int(i) for i in trees[li].query(pt)
                            if int(i) in pours and per_layer[li][int(i)].intersects(pt)), None)
                if hit is not None:
                    inside[hit].append(shape)
            for i in pours:
                merged = unary_union(inside[i]) if inside[i] else None
                entries[i]["p"] = "".join(poly_path(g) for g in shapely.get_parts(merged)
                                          if g.geom_type == "Polygon") if merged is not None else ""
        def net_at(shape, li=li):
            if trees[li] is None:
                return 0
            pt = shape.representative_point()
            hit = next((int(i) for i in trees[li].query(pt) if per_layer[li][int(i)].intersects(pt)), None)
            return net_of(offset[li] + hit) if hit is not None else 0
        # inner layers are under the laminate: no mask, nothing bare
        bare[li] = exposed(masks.get(name) or flashes[li], per_layer[li]) if name in ("top", "bottom") else []
        out_layers.append({"name": name, "islands": entries, "pads": pad_list(flashes[li], net_at),
                           "pp": "".join(poly_path(g) for g in bare[li])})
        nets_at.append(net_at)
    out_holes = [[round(x, 3), round(-y, 3), round(d, 3), net_of(gi) if gi is not None else 0]
                 for (x, y, d), gi in zip(holes, hole_island)]

    # Optional Sprint Layout file: pad labels become net names, pads tie components to nets.
    names, alts, parts, components, lay6_note = {}, {}, {}, [], None
    lay_pads = None     # pads of an aligned layout file
    layer_index = {name: li for li, (name, _) in enumerate(layers)}
    # A Sprint Layout file comes first; an IPC-D-356 netlist does the same job for any CAD program.
    sources = [kfile] if kc else (
        [f for f in sorted(src.iterdir()) if f.suffix.lower() == ".lay6"] +
        [f for f in sorted(src.iterdir()) if f.is_file() and f.suffix.lower() not in (".lay6", ".kicad_pcb")
         and not classify(f.name) and not silk_side(f.name) and not is_drill(f)
         and (ipc356.looks_like(f) or boardview.looks_like(f))])
    for f in sources:
        if kc:
            lay, dx, dy = kc, 0.0, 0.0      # the board file's own pads: already in place
            if kc["unfilled"]:
                lay6_note = (f"{kc['unfilled']} copper zone(s) were saved unfilled and are missing: "
                             "fill all zones in KiCad (B), save and upload again")
        elif f.suffix.lower() == ".lay6":
            try:
                lay = lay6.read(f)
            except (lay6.Lay6Error, struct.error) as e:
                lay6_note = f"could not read {f.name}: {e}"
                break
            # The Gerber export may use another origin than the layout file, so the
            # through-hole pads are matched against the drill holes to find the shift.
            dx, dy, matched = align_offset([(p["x"], p["y"]) for p in lay["pads"] if p["tht"]],
                                           [(x, y) for x, y, _ in holes])
        elif boardview.looks_like(f):
            try:
                lay = boardview.layout(boardview.parse(f))
            except (boardview.BoardviewError, ValueError) as e:
                lay6_note = f"could not read {f.name}: {e}"
                break
            dx, dy, matched = align_offset([(p["x"], p["y"]) for p in lay["pads"] if p["tht"]],
                                           [(x, y) for x, y, _ in holes])
        else:
            try:
                lay = ipc356.read(f)
            except (ipc356.IpcError, ValueError) as e:
                lay6_note = f"could not read {f.name}: {e}"
                break
            # The same: shift onto the drill holes. Some writers get the units wrong, so the other unit is tried too.
            tries = [lay, ipc356.rescaled(lay, ipc356.MICRON / ipc356.INCH if lay["scale"] == ipc356.INCH
                                          else ipc356.INCH / ipc356.MICRON)]
            fits = [(align_offset([(p["x"], p["y"]) for p in t["pads"] if p["tht"]],
                                  [(x, y) for x, y, _ in holes]), t) for t in tries]
            (dx, dy, matched), lay = max(fits, key=lambda e: e[0][2])
        if not kc and matched < 0.8:
            lay6_note = (f"{f.name} does not line up with the drill file "
                         f"(only {matched:.0%} of its pads sit on a hole), so it was not used")
            break
        for pad in lay["pads"]:
            pad["x"] += dx
            pad["y"] += dy
            pad["outline"] = [(x + dx, y + dy) for x, y in pad["outline"]]
        lay_pads = lay["pads"]
        for li, (name, _) in enumerate(layers):
            if name in ("top", "bottom") and not kc:
                drawn = drawn_pads([p for p in lay_pads if p["comp"] and not p["tht"] and p["layer"] == name],
                                   flashes[li], bare[li])
                out_layers[li]["pads"] += pad_list(drawn, nets_at[li])
        votes, members, said = {}, {}, []       # said: (pad, its net), where the file says something about the net
        for pad in lay["pads"]:
            li = layer_index.get(pad["layer"])
            if li is None or trees[li] is None:
                continue
            pt = Point(pad["x"], pad["y"])
            hit = next((int(i) for i in trees[li].query(pt) if per_layer[li][int(i)].intersects(pt)), None)
            if pad["label"] or pad.get("nc"):
                at = offset[li] + hit if hit is not None else next(     # a pad's middle may be drilled away
                    (gi for (x, y, d), gi in zip(holes, hole_island) if gi is not None and math.hypot(x - pt.x, y - pt.y) <= d / 2), None)
                said.append((pad, net_of(at) if at is not None else 0))
            if hit is None:
                continue
            n = net_of(offset[li] + hit)
            if pad["label"]:
                votes.setdefault(n, collections.Counter())[pad["label"]] += 1
            comp = lay["components"].get(pad["comp"])
            if comp and comp["name"]:
                members.setdefault(n, set()).add(comp["name"])
        for n, c in votes.items():
            ranked = [k for k, _ in c.most_common()]
            names[n] = ranked[0]
            if len(ranked) > 1:
                alts[n] = ranked[1:]
        parts = {n: sorted(v, key=natural_key) for n, v in members.items()}
        # Pin numbers, where the layout file has them (IPC-D-356, KiCad; Sprint Layout has none):
        # x, y (screen axes) and number of each pad, kept with its part.
        pins = {}
        for pad in lay["pads"]:
            if pad.get("pin") and pad["comp"] in lay["components"]:
                pins.setdefault(pad["comp"], {})[pad["pin"]] = [round(pad["x"], 3), round(-pad["y"], 3), pad["pin"]]
        # For the lookups: pads the file gives no number for, as [x, y], and pads it puts on another net than
        # the copper does, as [x, y, net name]. "N/C" (not connected) only says something against copper that
        # has a name: these files also use it for nets they have no name for.
        bare_pads, netlist = {}, {}
        for pad in lay["pads"]:
            if not pad.get("pin"):
                bare_pads.setdefault(pad["comp"], []).append([round(pad["x"], 3), round(-pad["y"], 3)])
        for pad, n in said:
            if (pad["label"] or "N/C") != names.get(n) and (pad["label"] or n in names):
                netlist.setdefault(pad["comp"], []).append([round(pad["x"], 3), round(-pad["y"], 3), pad["label"] or "N/C"])
        for key, c in lay["components"].items():
            if not c["name"]:
                continue
            box, approx = c["box"], 0
            if box is None:                                 # no pads belong to it: mark where its name is printed
                if c["pos"] is None:
                    continue
                box, approx = (c["pos"][0] - 1, c["pos"][1] - 1, c["pos"][0] + 1, c["pos"][1] + 1), 1
            components.append(component_entry(c, box, dx, dy, approx))
            if pins.get(key):
                components[-1]["pins"] = sorted(pins[key].values(), key=lambda p: natural_key(p[2]))
            components[-1].update({k: v[key] for k, v in (("pads", bare_pads), ("netlist", netlist)) if v.get(key)})
        break

    # Without a usable layout file, a pick-and-place list still locates the parts (as markers).
    if not components:
        for f in sorted(src.iterdir()):
            if f.suffix.lower() not in (".txt", ".csv", ".pos", ".mnt", ".xy", ".pnp"):
                continue
            rows = pnp.read(f)
            if len(rows) >= 2:
                components = [component_entry(c, (c["x"] - 1, c["y"] - 1, c["x"] + 1, c["y"] + 1), 0, 0, 1)
                              for c in rows]
                break

    # Names given by hand in the admin site go on top of whatever the files say.
    ov = overrides.load(Path(out).parent)
    overrides.add_parts(components, ov)         # parts made from pads by hand, so they can be renamed like the rest
    renamed, lost = {}, overrides.apply_components(components, parts, ov)
    for e in ov["nets"]:
        pt, n = Point(e["x"], -e["y"]), None
        on = [layer_index[e["layer"]]] if e["layer"] in layer_index else [] if e["layer"] else range(len(layers))
        for li in on:
            if trees[li] is None:
                continue
            hit = next((int(i) for i in trees[li].query(pt) if per_layer[li][int(i)].intersects(pt)), None)
            if hit is not None:
                n = net_of(offset[li] + hit)
                break
        if n is None and e["was"]:          # the copper moved: the net that still has the original name
            same = [k for k, v in names.items() if v == e["was"] and k not in renamed]
            n = same[0] if len(same) == 1 else None
        if n is None:
            lost += 1
            continue
        if n not in renamed:
            renamed[n] = {"x": e["x"], "y": e["y"], "layer": e["layer"], "was": names.get(n, "")}
        if e["name"]:
            names[n] = e["name"]
        else:
            names.pop(n, None)
    if lost:
        lay6_note = ((lay6_note + " ") if lay6_note else "") + \
            f"{lost} hand-made name(s) no longer match anything on the board and were left out."

    # Protected boards: publish pads only. Traces, pours, vias and inner layers never leave the server.
    if pads_only:
        outer = [li for li, (name, _) in enumerate(layers) if name in ("top", "bottom")]
        kept = {li: [] for li in outer}
        if lay_pads is not None:
            ftrees = {li: STRtree(flashes[li]) if flashes[li] else None for li in outer}
            seen = {li: set() for li in outer}
            for pad in lay_pads:
                if not pad["comp"]:
                    continue                                # a via or loose pad: not part of any component
                pt = Point(pad["x"], pad["y"])
                own = layer_index.get(pad["layer"])
                for li in (outer if pad["tht"] else [own] if own in outer else []):
                    hit = None
                    if ftrees[li] is not None:
                        hit = next((int(i) for i in ftrees[li].query(pt) if flashes[li][int(i)].contains(pt)), None)
                    if hit is not None:
                        if hit not in seen[li]:
                            seen[li].add(hit)
                            kept[li].append(flashes[li][hit])
                    elif li == own:                         # drawn, not flashed: take the shape from the layout file
                        shape = (Point(pad["x"], pad["y"]).buffer(pad["r"], quad_segs=QUAD_SEGS) if pad["tht"]
                                 else Polygon(pad["outline"]) if len(pad["outline"]) >= 3 else None)
                        if shape is not None and shape.is_valid and not shape.is_empty:
                            kept[li].append(shape)
        else:
            kept = {li: list(flashes[li]) for li in outer}
            lay6_note = lay6_note or "No layout file: via pads are shown too, since they cannot be told from component pads."
        out_layers, all_kept = [], []
        for li in outer:
            entries = []
            for shape in kept[li]:
                pt = shape.representative_point()
                hit = next((int(i) for i in trees[li].query(pt) if per_layer[li][int(i)].intersects(pt)), None)
                if hit is None:
                    continue
                entries.append({"n": net_of(offset[li] + hit),
                                "b": [round(shape.bounds[0], 3), round(-shape.bounds[3], 3),
                                      round(shape.bounds[2], 3), round(-shape.bounds[1], 3)],
                                "d": poly_path(shape)})
                all_kept.append(shape)
            out_layers.append({"name": layers[li][0], "islands": entries,
                               "pads": [[round((e["b"][0] + e["b"][2]) / 2, 3), round((e["b"][1] + e["b"][3]) / 2, 3),
                                         round(e["b"][2] - e["b"][0], 3), round(e["b"][3] - e["b"][1], 3), e["n"]]
                                        for e in entries]})
        pad_tree = STRtree(all_kept) if all_kept else None
        out_holes = [h for h, (x, y, d) in zip(out_holes, holes)        # only holes that sit in a published pad
                     if h[3] and pad_tree is not None
                     and any(all_kept[int(i)].contains(Point(x, y)) for i in pad_tree.query(Point(x, y)))]

    allb = shapely.total_bounds(shapely.GeometryCollection([p for _, p in islands]))

    # A small picture for the board list: the outer layers (inner planes would hide everything), published shapes only.
    shown = ([(layers[li][0], kept[li]) for li in outer] if pads_only
             else [(name, per_layer[li]) for li, (name, _) in enumerate(layers) if name in ("top", "bottom")])
    try:
        top = [li for li, (name, _) in enumerate(layers) if name == "top"]
        thumb.render(shown, allb, Path(out).with_name("thumb.tmp.png"),
                     pads=(kept[top[0]] if pads_only else bare.get(top[0])) if top else None)
    except Exception as e:          # a missing picture must not fail the board
        print(f"  thumbnail failed: {e}", file=sys.stderr)
    bbox = [round(allb[0], 3), round(-allb[3], 3), round(allb[2], 3), round(-allb[1], 3)]

    outline = list(kc["outline"]) if kc else []
    for f in src.iterdir():
        if not kc and "outline" in f.name.lower():
            for obj in GerberFile.open(f).objects:
                for p in obj.to_primitives("mm"):
                    if isinstance(p, gp.Line):
                        outline.append([round(p.x1, 3), round(-p.y1, 3), round(p.x2, 3), round(-p.y2, 3)])

    silk = dict(kc["silk"]) if kc and silk_out else {}
    if silk_out:
        for f in ([] if kc else sorted(src.iterdir())):
            side = silk_side(f.name) if f.is_file() else None
            if side and side not in silk:
                silk[side] = silk_layer(f)
        if silk:
            raw = gzip.compress(json.dumps(silk, separators=(",", ":")).encode(), 6)
            Path(silk_out).write_bytes(raw)

    data = {"unit": "mm", "bbox": bbox, "silk": sorted(silk), "protected": bool(pads_only), "nets": len(net_id),
            "layers": out_layers, "holes": out_holes, "outline": outline,
            "names": names, "alts": alts, "parts": parts, "components": components, "renamed": renamed}
    lost_pins = overrides.apply_pins(data, ov)     # pin numbers given by hand, and added parts on their nets
    if lost_pins:
        lay6_note = ((lay6_note + " ") if lay6_note else "") + \
            f"{lost_pins} hand-made pin number(s) found no part and were left out."
    raw = json.dumps(data, separators=(",", ":")).encode()
    if str(out).endswith(".gz"):
        raw = gzip.compress(raw, 6)
    Path(out).write_bytes(raw)
    # one summary line on stdout for the caller
    print(json.dumps({"nets": len(net_id), "layers": [l["name"] for l in out_layers], "holes": len(out_holes),
                      "named": len(names), "components": len(components), "note": lay6_note,
                      "copper_layers": len(layers),
                      "width": round(bbox[2] - bbox[0], 2), "height": round(bbox[3] - bbox[1], 2)}))
    print(f"  {len(islands)} islands, {len(holes)} holes, {len(net_id)} nets, "
          f"{time.time() - t0:.1f}s, {Path(out).stat().st_size / 1e6:.1f} MB", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None,
         pads_only=len(sys.argv) > 4 and sys.argv[4] == "pads-only")

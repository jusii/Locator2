"""Answers about a board, for programs and AI assistants: where a net goes, what a pin is on, where it sits.

Works on a board's published geometry only, so it can never tell more than the viewer shows.
No web code here: api.py puts these answers on web addresses.

Nets are copper: every list follows what the copper connects, as the viewer does. Where the board's
netlist file says otherwise, the answer says so under "doubts" and leaves both readings standing.
"""
import collections
import heapq
import math
import re
import threading

from . import store

TURNS = (0, 90, 180, 270)
SIDES = {"t": "top", "b": "bottom", "": "through-hole"}
NEAR = 0.25             # mm: pads closer than this in x (or y) are in the same column (or row)
MAX_LIST = 60           # pins listed for one net unless more are asked for
CACHE = 6               # boards kept in memory

Pin = collections.namedtuple("Pin", "part no x y w h side net label")


class NotFound(Exception):
    """Nothing by that name. near: names that come close."""
    def __init__(self, text, near=()):
        super().__init__(text)
        self.near = list(near)


class Refused(Exception):
    """This board does not publish that."""


def plain(text):
    """A name reduced to what people type: no case, no underscores or marks for active-low."""
    return re.sub(r"[^a-z0-9+]", "", text.lower())


def natural(text):
    return [(0, int(t), "") if t.isdigit() else (1, 0, t.lower()) for t in re.split(r"(\d+)", text) if t]


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ---- loading ----

_cache, _lock = collections.OrderedDict(), threading.Lock()


def load(slug):
    """The Board for a slug, read again when its data has changed."""
    path = store.geometry_path(slug)
    try:
        st = path.stat()
    except OSError:
        raise NotFound("this board has no data")
    stamp = (st.st_mtime_ns, st.st_size)
    with _lock:
        hit = _cache.get(slug)
        if hit is None or hit[0] != stamp:
            hit = (stamp, Board(slug, store.read_geometry(slug)))
            _cache[slug] = hit
        _cache.move_to_end(slug)
        while len(_cache) > CACHE:
            _cache.popitem(last=False)
        return hit[1]


class Copper:
    """The published pads and holes, to find what a part's pins sit on."""
    def __init__(self, data):
        self.cells = {"t": collections.defaultdict(list), "b": collections.defaultdict(list)}
        for layer in data.get("layers") or []:
            cells = self.cells.get({"top": "t", "bottom": "b"}.get(layer["name"]))
            if cells is None:
                continue
            for pad in layer.get("pads") or []:
                x, y, w, h, _ = pad
                for i in range(math.floor(x - w / 2), math.floor(x + w / 2) + 1):
                    for j in range(math.floor(y - h / 2), math.floor(y + h / 2) + 1):
                        cells[i, j].append(pad)
        self.holes = collections.defaultdict(list)
        for hole in data.get("holes") or []:
            self.holes[round(hole[0]), round(hole[1])].append(hole)

    def pad_at(self, x, y, side):
        """The smallest pad under a point: a larger one may reach over from the next pin."""
        on = [p for p in self.cells[side].get((math.floor(x), math.floor(y)), ())
              if abs(p[0] - x) <= p[2] / 2 and abs(p[1] - y) <= p[3] / 2]
        return min(on, key=lambda p: p[2] * p[3]) if on else None

    def hole_at(self, x, y):
        return next((h for i in (-1, 0, 1) for j in (-1, 0, 1) for h in self.holes.get((round(x) + i, round(y) + j), ())
                     if math.hypot(h[0] - x, h[1] - y) <= h[2] / 2), None)

    def pins_of(self, c):
        """A part's pins: the numbered ones, then the pads without a number."""
        side = c.get("s", "t")
        at = [(x, y, no) for x, y, no in c.get("pins") or []]
        at += [(x, y, "") for x, y in c.get("pads") or []
               if not any(abs(x - q[0]) < 0.25 and abs(y - q[1]) < 0.25 for q in at)]     # numbered by hand since
        said = [tuple(e) for e in c.get("netlist") or []]
        out = []
        for x, y, no in at:
            own, other, hole = self.pad_at(x, y, side), self.pad_at(x, y, "b" if side == "t" else "t"), self.hole_at(x, y)
            pad = own or other
            label = next((name for a, b, name in said if abs(a - x) < 0.01 and abs(b - y) < 0.01), "")
            px, py, w, h = pad[:4] if pad else (x, y, 0, 0)
            through = hole is not None and (pad is None or own is not None and other is not None)
            out.append(Pin(c["n"], no, px, py, w, h, "" if through else side if own or not pad else "b" if side == "t" else "t",
                           pad[4] if pad else hole[3] if hole else 0, label))
        return out

    def unlisted(self, c, own, taken):
        """Pads of a part that its netlist leaves out, usually unused pins: without them, counting along a row
        of pins goes wrong. A pad counts as the part's own when it lies in or at the part's box, has the size of
        the part's pins, and stands in line with at least two of them, and no part has it already (taken: tenths of a mm)."""
        if len(own) < 4 or not any(p.no for p in own):
            return []
        side, (x0, y0, x1, y1), out = c.get("s", "t"), c["b"], []
        near = {tuple(p) for i in range(math.floor(x0 - 0.3), math.floor(x1 + 0.3) + 1)
                for j in range(math.floor(y0 - 0.3), math.floor(y1 + 0.3) + 1) for p in self.cells[side].get((i, j), ())}
        for x, y, w, h, n in sorted(near):
            if not (x0 - 0.3 <= x <= x1 + 0.3 and y0 - 0.3 <= y <= y1 + 0.3):
                continue
            like = [p for p in own if abs(p.w - w) < 0.03 and abs(p.h - h) < 0.03]
            if max(sum(abs(p.x - x) < 0.03 for p in like), sum(abs(p.y - y) < 0.03 for p in like)) < 2:
                continue
            key = (round(x * 10), round(y * 10))
            if any((key[0] + i, key[1] + j) in taken for i in (-1, 0, 1) for j in (-1, 0, 1)):
                continue
            taken.add(key)
            out.append(Pin(c["n"], "", x, y, w, h, own[0].side, n, ""))
        return out


class Board:
    def __init__(self, slug, data):
        self.slug = slug
        self.protected = bool(data.get("protected"))
        self.pictures = not data.get("layers")
        self.bbox = data.get("bbox") or [0, 0, 0, 0]
        self.names = {int(k): v for k, v in (data.get("names") or {}).items()}
        self.alts = {int(k): v for k, v in (data.get("alts") or {}).items()}
        self.on_net = {int(k): v for k, v in (data.get("parts") or {}).items()}      # net -> part names
        self.layers = [l["name"] for l in data.get("layers") or []]
        self.planes = {i["n"] for l in data.get("layers") or [] for i in l["islands"] if "p" in i}
        copper = Copper(data)
        self.parts, self.pins, self.by_net = {}, {}, collections.defaultdict(list)
        for c in data.get("components") or []:
            self.parts.setdefault(c["n"], c)
            if c["n"] in self.pins:
                continue
            self.pins[c["n"]] = copper.pins_of(c)
        taken = {(round(p.x * 10), round(p.y * 10)) for own in self.pins.values() for p in own}
        for name, own in self.pins.items():
            own += copper.unlisted(self.parts[name], own, taken)
            for p in own:
                self.by_net[p.net].append(p)
        self.by_net.pop(0, None)
        self.ids = collections.defaultdict(list)                                    # name -> copper nets, biggest first
        for n, name in self.names.items():
            self.ids[name].append(n)
        for ids in self.ids.values():
            ids.sort(key=lambda n: (-len(self.by_net.get(n, ())), -len(self.on_net.get(n, ())), n))
        self.labelled = collections.defaultdict(list)                               # netlist name -> pins on other copper
        for own in self.pins.values():
            for p in own:
                if p.label:
                    self.labelled[p.label].append(p)
        self.numbered = sum(1 for own in self.pins.values() for p in own if p.no)
        self.laid_out, self.pitch = {}, {}
        self.upper = {}
        for name in self.parts:
            self.upper.setdefault(name.upper(), name)

    # ---- finding things ----

    def part_name(self, text):
        name = text.strip()
        if name in self.parts:
            return name
        if name.upper() in self.upper:
            return self.upper[name.upper()]
        raise NotFound(f"no part is called {name[:60]}", self.close(name, self.parts))

    def net_ids(self, text):
        """The copper nets a name (or a net number) stands for, biggest first."""
        name = text.strip()
        if name in self.ids:
            return self.ids[name]
        same = [k for k in self.ids if k.lower() == name.lower()]
        if len(same) == 1:
            return self.ids[same[0]]
        if re.fullmatch(r"#?\d{1,7}", name):
            n = int(name.lstrip("#"))
            if n in self.by_net or n in self.on_net or n in self.names:
                return [n]
        raise NotFound(f"no net is called {name[:60]}", same or self.close(name, self.ids))

    def pin(self, text):
        """U300.4 -> its pads (usually one)."""
        ref, dot, no = text.strip().rpartition(".")
        if not dot or not no:
            raise NotFound("write a pin as PART.PIN, for example U300.4")
        part = self.part_name(ref)
        own = self.pins[part]
        hit = [p for p in own if p.no and p.no.upper() == no.upper()]
        if hit:
            return hit
        if not any(p.no for p in own):
            raise NotFound(f"{self.no_numbers()} Ask for the part {part} instead: its pads are listed by place.")
        raise NotFound(f"{part} has no pin {no[:20]}")

    def no_numbers(self):
        return "This board's data has no pin numbers for this part."

    @staticmethod
    def close(text, names):
        want = plain(text)
        if not want:
            return []
        hits = [n for n in names if want in plain(n) or (len(plain(n)) > 2 and plain(n) in want)]
        return sorted(hits, key=lambda n: (plain(n) != want, abs(len(n) - len(text)), natural(n)))[:8]

    # ---- names for things ----

    def net_name(self, n):
        return self.names.get(n) or (f"unnamed net #{n}" if n else "no copper")

    @staticmethod
    def pin_name(p):
        return f"{p.part}.{p.no}" if p.no else f"{p.part} (pad without a number)"

    # ---- place in words ----

    def seen(self, x, y, side, turn):
        """A board point as it lies in front of someone looking at that side: x to the right, y down.
        The turn is given for the top side; the board is then turned over left to right, as in the viewer."""
        for _ in range(turn // 90):
            x, y = -y, x
        return (-x if side == "b" else x), y

    def edges(self, part, turn):
        """A part's pads as seen: their points, and for each what rows_of() says of it."""
        if (part, turn) not in self.laid_out:
            side = self.parts[part].get("s", "t")
            pts = [self.seen(p.x, p.y, side, turn) for p in self.pins[part]]
            self.laid_out[part, turn] = pts, rows_of(pts)
        return self.laid_out[part, turn]

    def place(self, p, turn):
        """Where a pin is on its part: 'bottom row, 5th of 21 from the right'."""
        own = self.pins[p.part]
        pts, rows = self.edges(p.part, turn)
        return say_place(*rows[own.index(p)], pts)

    def neighbours(self, p, turn):
        """The pads beside a pin in its row, with their nets."""
        own = self.pins[p.part]
        _, rows = self.edges(p.part, turn)
        group, i, size, axis = rows[own.index(p)]
        words = ("left", "right") if axis == "x" else ("above", "below")
        out = {}
        for word, j in zip(words, (i - 1, i + 1)):
            for k, r in enumerate(rows):
                if r[0] == group and r[1] == j and r[3] == axis:
                    out[word] = f"{self.pin_name(own[k])} {self.net_name(own[k].net)}"
        return out

    def counting(self, part, turn):
        """Where pin 1 is and which way the numbers run."""
        own = self.pins[part]
        first = next((p for p in own if p.no == "1"), None)
        if first is None or len(own) < 3:
            return None
        out = {"pin_1": self.place(first, turn)}
        pts, _ = self.edges(part, turn)
        order = sorted((int(p.no), pt) for p, pt in zip(own, pts) if p.no.isdigit())
        cx, cy = sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts)
        steps = []
        for (a, (x0, y0)), (b, (x1, y1)) in zip(order, order[1:]):
            if b == a + 1:
                steps.append((x0 - cx) * (y1 - cy) - (y0 - cy) * (x1 - cx))
        on = [s for s in steps if abs(s) > 1e-6]
        if len(on) >= 3 and len(set(round(x, 1) for x, _ in pts)) > 1 and len(set(round(y, 1) for _, y in pts)) > 1:
            share = sum(s > 0 for s in on) / len(on)
            if share > 0.9 or share < 0.1:
                out["numbers_run"] = "clockwise" if share > 0.5 else "counter-clockwise"
        return out

    def landmark(self, p, turn):
        """The nearest larger part on the side of the pin's edge: something to find it by."""
        own = self.pins[p.part]
        side = self.parts[p.part].get("s", "t")
        _, rows = self.edges(p.part, turn)
        group = rows[own.index(p)][0]
        way = {"left side": (-1, 0), "right side": (1, 0), "top row": (0, -1), "bottom row": (0, 1)}.get(group)
        if way is None:
            return None
        x, y = self.seen(p.x, p.y, side, turn)
        best = None
        for name, c in self.parts.items():
            if name == p.part or c.get("s", "t") != side or len(self.pins[name]) < 8:
                continue
            b = c["b"]
            qx, qy = self.seen((b[0] + b[2]) / 2, (b[1] + b[3]) / 2, side, turn)
            along, across = (qx - x) * way[0] + (qy - y) * way[1], abs((qx - x) * way[1]) + abs((qy - y) * way[0])
            if along > 0 and across <= along and (best is None or along + across < best[0]):
                best = (along + across, name)
        b = self.parts[p.part]["b"]
        near = best and best[0] <= 2 * max(b[2] - b[0], b[3] - b[1])        # further off it is no help
        return f"this edge faces {best[1]}" if near else None

    def beside(self, x, y, side, turn, skip=None, big=False):
        """A point put in words by the nearest pin with a number: '3 pin spacings above U150.73, inside U150's outline'.
        In pin spacings, not mm: some boards' files are drawn to a wrong scale. big: only parts with many pins."""
        best = None
        for part, own in self.pins.items():
            if part == skip or len(own) < (8 if big else 2):
                continue
            for p in own:
                if (p.side or side) == side and p.no:
                    d = math.dist((p.x, p.y), (x, y))
                    if best is None or d < best[0]:
                        best = (d, p)
        if best is None:
            return None
        d, p = best
        if p.part not in self.pitch:
            own = self.pins[p.part]
            self.pitch[p.part] = min((math.dist(q[2:4], r[2:4]) for i, q in enumerate(own) for r in own[:i]
                                      if math.dist(q[2:4], r[2:4]) > 0.1), default=1.0)
        (x0, y0), (x1, y1) = self.seen(p.x, p.y, side, turn), self.seen(x, y, side, turn)
        steps, dx, dy = d / self.pitch[p.part], x1 - x0, y1 - y0
        if steps < 0.4:
            return f"at {self.pin_name(p)}"
        ways = [w for w, yes in (("above" if dy < 0 else "below", abs(dy) > 0.4 * abs(dx)),
                                 ("left of" if dx < 0 else "right of", abs(dx) > 0.4 * abs(dy))) if yes]
        far = f"{steps:.0f} pin spacings" if steps >= 1.5 else "1 pin spacing"
        text = f"about {far} {' and '.join(ways)} {self.pin_name(p)}"
        b = self.parts[p.part]["b"]
        if self.parts[p.part].get("s", "t") == side and len(self.pins[p.part]) > 3 and b[0] < x < b[2] and b[1] < y < b[3]:
            text += f", inside {p.part}'s outline"
        return text

    def spot(self, part, turn):
        """Where a part is on the board: (area in words, share from the left, share from the top)."""
        c = self.parts[part]
        side, b = c.get("s", "t"), c["b"]
        x, y = self.seen((b[0] + b[2]) / 2, (b[1] + b[3]) / 2, side, turn)
        corners = [self.seen(self.bbox[i], self.bbox[j], side, turn) for i, j in ((0, 1), (2, 3))]
        x0, x1 = sorted(q[0] for q in corners)
        y0, y1 = sorted(q[1] for q in corners)
        fx, fy = (x - x0) / ((x1 - x0) or 1), (y - y0) / ((y1 - y0) or 1)
        col = "left" if fx < 1 / 3 else "right" if fx > 2 / 3 else "middle"
        row = "top" if fy < 1 / 3 else "bottom" if fy > 2 / 3 else "middle"
        return "middle" if row == col else row if col == "middle" else col if row == "middle" else f"{row} {col}", fx, fy

    def where(self, part, turn):
        area, fx, fy = self.spot(part, turn)
        return (f"{SIDES[self.parts[part].get('s', 't')]} side, {area} of the board: {100 * fx:.0f}% from the left, "
                f"{100 * fy:.0f}% from the top")

    def near(self, part, turn):
        """What a small part is next to."""
        c = self.parts[part]
        b = c["b"]
        return None if len(self.pins[part]) >= 8 else self.beside((b[0] + b[2]) / 2, (b[1] + b[3]) / 2, c.get("s", "t"), turn, part, big=True)

    # ---- doubts: where the netlist file and the copper disagree ----

    def pin_doubts(self, p):
        out = []
        if p.label:
            out.append(f"{self.pin_name(p)}: the netlist says {said(p.label)}, but in the copper data it is on "
                       f"{self.net_name(p.net)}.")
        name = self.names.get(p.net)
        if name and self.ids[name][0] != p.net and p in self.claimed(p.net):
            out.append(f"{self.pin_name(p)}: named {name}, but in the copper data it is not connected to the main "
                       f"{name} net.")
        return out

    def claimed(self, n):
        """The pads on a net that the board's files put there: not the unused ones found beside a part's numbered pins."""
        return [p for p in self.by_net.get(n, ()) if p.no or not any(q.no for q in self.pins[p.part])]

    def net_doubts(self, name, ids):
        """Doubts about a named net: pieces cut off from it, and pins that only one of the two sources puts on it.
        ids: its pieces of copper, the one asked about first."""
        out = []
        main = self.ids[name][0]
        if ids[0] != main:
            for p in self.claimed(ids[0]):
                out += self.pin_doubts(p)
            return out
        for n in ids[1:]:
            cut = self.claimed(n)
            if cut:
                out.append(f"{', '.join(self.pin_name(p) for p in cut[:12])}: named {name}, but in the copper data "
                           f"not connected to the rest of the net.")
        for p in self.labelled.get(name, ()):
            out.append(f"{self.pin_name(p)}: the netlist says {name}, but in the copper data it is on {self.net_name(p.net)}.")
        for p in self.by_net.get(ids[0], ()):
            if p.label:
                out.append(f"{self.pin_name(p)}: on this copper, but the netlist says {said(p.label)}.")
        return out

    def all_doubts(self):
        out = []
        for name in sorted(self.ids, key=natural):
            ids = self.ids[name]
            for n in ids[1:]:
                for p in self.claimed(n):
                    out.append({"pin": self.pin_name(p), "kind": "cut off", "netlist": name,
                                "copper": f"net #{n}, not joined to the main {name} net (#{ids[0]})"})
        for name in sorted(self.labelled, key=natural):
            for p in self.labelled[name]:
                out.append({"pin": self.pin_name(p), "kind": "different net", "netlist": said(name), "copper": self.net_name(p.net)})
        return out


CHECK = ("The board's files disagree about the pins named under doubts. Check those with a meter or the schematic "
         "before relying on them. No disagreement was found about the other pins, which does not prove them right.")


def said(label):
    return "not connected" if label == "N/C" else label


def groups(values):
    """Sorted values -> {value: index of its group}: values closer than NEAR to the next one share a group."""
    out, i, last = {}, 0, None
    for v in sorted(set(values)):
        if last is not None and v - last > NEAR:
            i += 1
        out[v], last = i, v
    return out


def rows_of(pts):
    """Sort pads into rows as an eye would: one line, two rows, four sides or a grid.
    Returns per pad (group name, place counted from the left or the top, group size, 'x' or 'y')."""
    gx, gy = groups(p[0] for p in pts), groups(p[1] for p in pts)
    nx, ny = max(gx.values(), default=0) + 1, max(gy.values(), default=0) + 1
    col, row = [gx[p[0]] for p in pts], [gy[p[1]] for p in pts]
    if len(pts) == 1:
        return [("only pad", 0, 1, "x")]
    if ny == 1:
        name, axis = [""] * len(pts), ["x"] * len(pts)
    elif nx == 1:
        name, axis = [""] * len(pts), ["y"] * len(pts)
    elif ny == 2 and nx >= ny:
        name, axis = [("top row", "bottom row")[r] for r in row], ["x"] * len(pts)
    elif nx == 2:
        name, axis = [("left side", "right side")[c] for c in col], ["y"] * len(pts)
    else:
        name, axis = [], []
        for c, r in zip(col, row):
            on = [w for w, yes in (("left side", c == 0), ("right side", c == nx - 1),
                                   ("top row", r == 0), ("bottom row", r == ny - 1)) if yes]
            name.append(on[0] if len(on) == 1 else None)
            axis.append("y" if on and on[0].endswith("side") else "x")
        if None in name and ny <= nx:           # not four sides: a grid, counted along its longer way
            name, axis = [f"row {r + 1} of {ny} from the top" for r in row], ["x"] * len(pts)
        elif None in name:
            name, axis = [f"column {c + 1} of {nx} from the left" for c in col], ["y"] * len(pts)
    members = collections.defaultdict(list)
    for i, g in enumerate(name):
        members[g].append(i)
    out = [None] * len(pts)
    for g, idx in members.items():
        idx.sort(key=lambda i: pts[i][0 if axis[i] == "x" else 1])
        for k, i in enumerate(idx):
            out[i] = (g, k, len(idx), axis[i])
    return out


def say_place(group, i, size, axis, pts):
    """('bottom row', 16, 21, 'x') -> 'bottom row, 5th of 21 from the right': counted from the nearer end."""
    if group == "only pad":
        return "its only pad"
    ends = ("left", "right") if axis == "x" else ("top", "bottom")
    if size == 1:
        return f"{group}, the only pad there"
    if size == 2:
        spot = f"the {ends[i]} one of 2"
    else:
        k, end = (i + 1, ends[0]) if i < size / 2 else (size - i, ends[1])
        spot = f"{ordinal(k)} of {size} from the {end}"
    return f"{group}, {spot}" if group else spot


# ---- the answers ----

def view(board, turn):
    """How the words left, right, top and bottom are meant in an answer."""
    turned = f"turned {turn} degrees clockwise from" if turn else "the way up"
    return {"turn": turn, "text": f"Places are as seen looking straight at the part's own side, with the board "
            f"{turned} {'how ' if turn else ''}the site first shows it. Bottom-side parts: the board turned over left to right."}


def pin_row(board, p, turn, net=False):
    row = {"pin": f"{p.part}.{p.no}" if p.no else p.part, "place": board.place(p, turn), "side": SIDES[p.side]}
    if not net:                             # a list of pins on many parts: say where each part is too
        area, fx, fy = board.spot(p.part, turn)
        below = ", seen from the bottom side" if board.parts[p.part].get("s", "t") == "b" else ""
        row["part_is_at"] = f"{area} of the board: {100 * fx:.0f}% from the left, {100 * fy:.0f}% from the top{below}"
    if not p.no:
        row["pin_number"] = "not in this board's data"
    if net:
        row["net"] = board.net_name(p.net)
    return row


def about(board):
    kinds = ("pictures only: parts can be found, nothing else" if board.pictures else
             "pads only: no traces, vias or paths" if board.protected else "full copper")
    everything = sum(len(v) for v in board.pins.values())
    return {"data": kinds, "copper_layers_shown": board.layers, "parts": len(board.parts),
            "named_nets": len(board.ids), "pads_of_parts": everything, "pin_numbers":
            "all" if everything and board.numbered == everything else f"{board.numbered} of {everything} pads" if board.numbered
            else "none: pins are given by place only" if everything
            else "none: nets list parts only",
            "doubts": len(board.all_doubts())}


def net(board, text, turn=0, limit=MAX_LIST):
    ids = board.net_ids(text)
    n = ids[0]
    name = board.names.get(n)
    pins = sorted(board.by_net.get(n, ()), key=lambda p: (natural(p.part), natural(p.no)))
    out = {"net": board.net_name(n), "net_number": n, "pins_total": len(pins),
           "pins": [pin_row(board, p, turn) for p in pins[:limit]]}
    if len(pins) > limit:
        out["more"] = f"{len(pins) - limit} more pins are not listed; ask with limit={len(pins)}"
    if not pins:
        out["parts"] = board.on_net.get(n, [])
        out["note"] = "This board's data does not say which pins these are. The board may need a Reprocess by its admin."
    if n in board.planes:
        out["plane"] = "This net has a copper pour or plane."
    main = board.ids[name][0] if name else n
    if main != n:
        out["piece_of"] = main
        out["note"] = f"Only a piece of copper named {name}, not joined to the main {name} net (#{main}). Ask for {name} to see that one."
    elif len(pins) == 1 and len(board.on_net.get(n, ())) < 2:
        out["note"] = "In the copper data this pin is connected to no other pin. It may be unused, or the data may miss a connection."
    elif not name:
        out["note"] = "This net has no name in the board's files. That does not mean its pins are unconnected."
    elif len(ids) > 1 and not any(board.by_net.get(i) for i in ids[1:]):
        out["note"] = f"{len(ids) - 1} more pieces of copper carry this name but have no part on them."
    doubts = board.net_doubts(name, ids) if name else []
    if doubts:
        out["doubts"], out["advice"] = doubts[:30], CHECK
    return out


def pin(board, text, turn=0, limit=MAX_LIST):
    pads = board.pin(text)
    p = pads[0]
    others = sorted((q for q in board.by_net.get(p.net, ()) if q not in pads), key=lambda q: (natural(q.part), natural(q.no)))
    out = {"pin": f"{p.part}.{p.no}", "net": board.net_name(p.net), "net_number": p.net,
           "place": board.place(p, turn), "side": SIDES[p.side], "beside_it": board.neighbours(p, turn),
           "part": {"name": p.part, **described(board, p.part), "where": board.where(p.part, turn)}}
    count, near = board.counting(p.part, turn), board.near(p.part, turn)
    if count:
        out["part"].update(count)
    if near:
        out["part"]["near"] = near
    mark = board.landmark(p, turn)
    if mark:
        out["landmark"] = mark
    if len(pads) > 1:
        out["pads"] = f"{len(pads)} pads carry this pin number; this is the first"
    out["also_on_this_net_total"] = len(others)
    out["also_on_this_net"] = [pin_row(board, q, turn) for q in others[:limit]]
    if len(others) > limit:
        out["more"] = f"{len(others) - limit} more pins are not listed; ask for the net"
    doubts = board.pin_doubts(p)
    if doubts:
        out["doubts"], out["advice"] = doubts, CHECK
    return out


def described(board, part):
    c = board.parts[part]
    empty = ("", "null", "IC null")                     # some files write the word for a missing value
    return {k: v for k, v in (("value", c.get("v")), ("package", c.get("p"))) if v and v not in empty}


def part(board, text, turn=0):
    name = board.part_name(text)
    own = board.pins[name]
    out = {"part": name, **described(board, name), "where": board.where(name, turn), **(board.counting(name, turn) or {}),
           **({"near": near} if (near := board.near(name, turn)) else {}),
           "pins_total": len(own), "pins": [pin_row(board, p, turn, net=True) for p in own]}
    if own and not any(p.no for p in own):
        out["note"] = board.no_numbers() + " Pads are given by place."
        for row in out["pins"]:
            del row["pin"], row["pin_number"]
    if not own:
        out["nets"] = sorted((board.net_name(n) for n, names in board.on_net.items() if name in names), key=natural)
        out["note"] = "This board's data lists no pads for this part."
    doubts = [d for p in own for d in board.pin_doubts(p)]
    if doubts:
        out["doubts"], out["advice"] = doubts, CHECK
    return out


def in_doubt(board, name):
    """For lists: a mark on nets whose own answer holds doubts."""
    return {"doubts": "yes, see the net"} if name and board.net_doubts(name, board.ids[name]) else {}


def search(board, text, limit=40):
    want = plain(text)
    if not want:
        raise NotFound("say what to search for")
    nets = [n for n in board.ids if want in plain(n)]
    parts = [n for n, c in board.parts.items() if want in plain(n) or want in plain(c.get("v") or "")]
    key = lambda n: (plain(n) != want, not plain(n).startswith(want), natural(n))
    cut = max(len(nets), len(parts)) > limit
    return {**({"more": f"only the first {limit} of each kind are listed; search for more of the name"} if cut else {}),
            "nets_total": len(nets), "nets": [{"net": n, "pins": len(board.by_net.get(board.ids[n][0], ())), **in_doubt(board, n)}
                                              for n in sorted(nets, key=key)[:limit]],
            "parts_total": len(parts), "parts": [{"part": n, **described(board, n), "side": SIDES[board.parts[n].get("s", "t")]}
                                                 for n in sorted(parts, key=key)[:limit]]}


def doubts(board):
    """Every pin the board's netlist file and its copper disagree about."""
    rows = board.all_doubts()
    return {"doubts_total": len(rows), "doubts": rows, "advice": CHECK,
            "note": "cut off: the pin has the net's name but no copper connection to its main part. "
                    "different net: the netlist and the copper put the pin on different nets."}


def shared(board, a, b):
    a, b = board.part_name(a), board.part_name(b)
    if a == b:
        raise NotFound("name two different parts")
    on = {}
    for name in (a, b):
        for p in board.pins[name]:
            if p.net:
                on.setdefault(p.net, {}).setdefault(name, []).append(p.no or "pad without a number")
    both = {n: v for n, v in on.items() if len(v) == 2}
    if not board.pins[a] or not board.pins[b]:
        both = {n: {a: [], b: []} for n, names in board.on_net.items() if a in names and b in names}
    rows = [{"net": board.net_name(n), a: v[a], b: v[b], **({"plane": True} if n in board.planes else {}),
             **in_doubt(board, board.names.get(n))}
            for n, v in sorted(both.items(), key=lambda e: (e[0] in board.planes, natural(board.net_name(e[0]))))]
    return {"parts": [a, b], "nets_total": len(rows), "nets": rows}


def netlist(board):
    """The whole board: every net with its pins, every part with its pins, and the doubts."""
    nets = []
    for n in sorted(set(board.by_net) | set(board.names) | set(board.on_net), key=lambda n: (n not in board.names, natural(board.net_name(n)), n)):
        pins = sorted(board.by_net.get(n, ()), key=lambda p: (natural(p.part), natural(p.no)))
        nets.append({"number": n, "name": board.names.get(n, ""), **({"plane": True} if n in board.planes else {}),
                     "pins": [f"{p.part}.{p.no}" if p.no else p.part for p in pins] or board.on_net.get(n, [])})
    parts = {name: {**described(board, name), "side": SIDES[c.get("s", "t")],
                    "pins": [{"pin": p.no, "net": p.net, "x": p.x, "y": p.y, "side": SIDES[p.side]} for p in board.pins[name]]}
             for name, c in sorted(board.parts.items(), key=lambda e: natural(e[0]))}
    return {"units": "mm as the board's files have them: x to the right, y down (often negative), from the files' own origin, "
                     "not the board's corner. Some boards are drawn to a wrong scale: compare a known pin spacing first.",
            "nets": nets, "parts": parts, "doubts": board.all_doubts()}


# ---- the way from one pin to another ----

def path(board, start, end, turn=0):
    """The copper between two pins as a list of layers and the holes between them."""
    if board.protected:
        raise Refused("this board is published without its traces, so paths are not available")
    a, b = board.pin(start)[0], board.pin(end)[0]
    out = {"from": board.pin_name(a), "to": board.pin_name(b), "net": board.net_name(a.net)}
    if a.net != b.net or not a.net:
        out["connected"] = False
        out["net"] = [board.net_name(a.net), board.net_name(b.net)]
        same = a.net and b.net and board.names.get(a.net) and board.names.get(a.net) == board.names.get(b.net)
        out["note"] = (f"Both pins are named {board.names[a.net]}, but in the copper data they sit on two separate pieces of "
                       "copper." if same else "In the copper data these two pins are not connected.")
        doubts = board.pin_doubts(a) + board.pin_doubts(b)
        if doubts:
            out["doubts"], out["advice"] = doubts, CHECK
        return out
    out["connected"] = True
    legs = route(store.read_geometry(board.slug), a, b)
    if legs is None:
        out["note"] = "The two pins are on one net, but the way between them could not be worked out."
        return out
    owner = {}
    for p in board.by_net[a.net]:
        if not p.side:
            owner[(round(p.x, 1), round(p.y, 1))] = board.pin_name(p)
    steps = []
    for layer, plane, (x, y), last in legs:
        step = {"layer": layer, "to": out["to"] if last else owner.get((round(x, 1), round(y, 1))) or "via"}
        if not last:
            step["top_side"] = board.beside(x, y, "t", turn)
            step["bottom_side"] = board.beside(x, y, "b", turn)
            step["at"] = {"x": round(x, 2), "y": round(y, 2)}
        if plane:
            step["plane"] = "connected through a plane or pour, no trace to follow"
        steps.append(step)
    out["steps"] = steps
    out["note"] = ("Each step is the copper on one layer up to the next hole; measure between the points to find a break. "
                   "It is the shortest way found; others may run in parallel. top_side and bottom_side say where the hole is "
                   "on either side, for the turn asked for. x and y are for the unturned top view, y down, from the files' own origin.")
    doubts = board.pin_doubts(a) + board.pin_doubts(b)
    if doubts:
        out["doubts"], out["advice"] = doubts, CHECK
    return out


def route(data, a, b):
    """[(layer, plane?, (x, y) where it ends, last?)] from pad a to pad b on the same net, or None.
    Points are the two pads and the net's holes; two points are joined when one piece of copper holds both."""
    import shapely
    from shapely.geometry import Point, Polygon
    pieces = []                                         # (layer, plane?, polygon)
    for l in data["layers"]:
        for i in l["islands"]:
            if i["n"] == a.net:
                rings = [[tuple(map(float, q.split())) for q in r.strip("Z").split("L")] for r in i["d"].split("M") if r]
                poly = Polygon(rings[0], rings[1:])
                shapely.prepare(poly)
                pieces.append((l["name"], "p" in i, poly))
    layer = {"t": "top", "b": "bottom"}
    points = [(a.x, a.y, 0.0, layer.get(a.side)), (b.x, b.y, 0.0, layer.get(b.side))]
    points += [(x, y, d, None) for x, y, d, n in data["holes"] if n == a.net]
    for k, p in enumerate((a, b)):                      # a through-hole pin reaches what its hole reaches
        if not p.side:
            near = min(points[2:], key=lambda h: math.dist(h[:2], (p.x, p.y)), default=None)
            if near and math.dist(near[:2], (p.x, p.y)) < 0.5:
                points[k] = (p.x, p.y, near[2], None)
    holds = [[] for _ in pieces]                        # piece -> its points
    at = [[] for _ in points]                           # point -> its pieces
    for k, (x, y, d, only) in enumerate(points):
        spot = Point(x, y).buffer(max(d / 2, 0.01), quad_segs=4)
        for j, (name, _, poly) in enumerate(pieces):
            if (only is None or only == name) and poly.intersects(spot):
                holds[j].append(k)
                at[k].append(j)
    best, queue, came = {0: 0.0}, [(0.0, 0)], {}
    while queue:
        cost, k = heapq.heappop(queue)
        if k == 1:
            break
        if cost > best[k]:
            continue
        for j in at[k]:
            for m in holds[j]:
                if m != k:
                    c = cost + math.dist(points[k][:2], points[m][:2]) + 2.0         # a hop costs 2 mm: fewer holes first
                    if c < best.get(m, math.inf):
                        best[m], came[m] = c, (k, j)
                        heapq.heappush(queue, (c, m))
    if 1 not in came:
        return None
    legs, k = [], 1
    while k:
        prev, j = came[k]
        legs.append((pieces[j][0], pieces[j][1], points[k][:2], k == 1))
        k = prev
    return legs[::-1]

"""The lookups on web addresses, for AI assistants, scripts and people: see llms.txt.

Read-only, and open to whoever can open the board in the viewer: the same check decides both.
"""
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from . import lookup, store


def site_address(request):
    return store.get_setting("public_address") or str(request.base_url).rstrip("/")


class Problem(Exception):
    """A question that has no answer: an HTTP status and what to say."""
    def __init__(self, status, body):
        super().__init__(body["error"])
        self.status, self.body = status, body


def ask(visible, address, slug, key, turn, make, link=None):
    """One answer about one board, for the web addresses and the MCP server alike.
    visible(slug, key): the board's summary, or a 404 when this visitor may not see it.
    make(board): the answer; link(answer): the part after # that shows it in the viewer."""
    try:
        summary = visible(slug, key)
    except HTTPException as e:
        raise Problem(e.status_code, {"error": e.detail})
    if turn not in lookup.TURNS:
        raise Problem(400, {"error": "turn must be 0, 90, 180 or 270"})
    try:
        board = lookup.load(slug)
        body = make(board)
    except lookup.NotFound as e:
        raise Problem(404, {"error": str(e), **({"did_you_mean": e.near} if e.near else {})})
    except lookup.Refused as e:
        raise Problem(403, {"error": str(e)})
    out = {"board": summary["title"], **body}
    if link is not None:
        q = {"board": slug, **({"turn": turn} if turn else {}), **({"key": key} if key else {})}
        out["view"] = lookup.view(board, turn)
        out["see_it"] = f"{address}/?{urlencode(q)}#{link(body)}"
    return out


def net_link(body):
    name = body["net"]
    return f"net={body['net_number']}" if name.startswith("unnamed net") or "piece_of" in body else "name=" + quote(name, safe="")


def pin_link(body):
    return "pin=" + quote(body.get("pin") or body["from"], safe="")


def part_link(body):
    return "comp=" + quote(body["part"], safe="")


def router(visible):
    r = APIRouter()

    def answer(request, slug, key, turn, make, link=None):
        try:
            return ask(visible, site_address(request), slug, key, turn, make, link)
        except Problem as e:
            return JSONResponse(e.body, e.status)

    @r.get("/api/boards/{slug}/about")
    def about(request: Request, slug: str, key: str = ""):
        return answer(request, slug, key, 0, lookup.about)

    @r.get("/api/boards/{slug}/nets/{name:path}")
    def net(request: Request, slug: str, name: str, key: str = "", turn: int = 0,
            limit: int = Query(lookup.MAX_LIST, ge=1, le=5000)):
        return answer(request, slug, key, turn, lambda b: lookup.net(b, name, turn, limit), net_link)

    @r.get("/api/boards/{slug}/pins/{name:path}")
    def pin(request: Request, slug: str, name: str, key: str = "", turn: int = 0):
        return answer(request, slug, key, turn, lambda b: lookup.pin(b, name, turn), pin_link)

    @r.get("/api/boards/{slug}/parts/{name:path}")
    def part(request: Request, slug: str, name: str, key: str = "", turn: int = 0):
        return answer(request, slug, key, turn, lambda b: lookup.part(b, name, turn), part_link)

    @r.get("/api/boards/{slug}/search")
    def search(request: Request, slug: str, q: str = "", key: str = ""):
        return answer(request, slug, key, 0, lambda b: lookup.search(b, q[:60]))

    @r.get("/api/boards/{slug}/doubts")
    def doubts(request: Request, slug: str, key: str = ""):
        return answer(request, slug, key, 0, lookup.doubts)

    @r.get("/api/boards/{slug}/shared")
    def shared(request: Request, slug: str, a: str, b: str, key: str = ""):
        return answer(request, slug, key, 0, lambda board: lookup.shared(board, a, b))

    @r.get("/api/boards/{slug}/path")
    def path(request: Request, slug: str, start: str = Query(alias="from"), to: str = Query(), key: str = "", turn: int = 0):
        return answer(request, slug, key, turn, lambda b: lookup.path(b, start, to, turn), pin_link)

    @r.get("/api/boards/{slug}/netlist.json")
    def netlist(request: Request, slug: str, key: str = ""):
        return answer(request, slug, key, 0, lookup.netlist)

    @r.get("/llms.txt")
    def guide(request: Request):
        text = (Path(__file__).resolve().parent / "llms.txt").read_text()
        return PlainTextResponse(text.replace("{site}", site_address(request)))

    return r

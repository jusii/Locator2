"""Public, read-only site: board list, board geometry and the viewer page."""
import json
import os
import tempfile
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import api, mcp_server, store

WEB = Path(__file__).resolve().parent.parent / "web"

def gzip_response(path):
    # The file is served as stored (gzip), so Content-Length is the packed
    # size; X-Raw-Length gives the unpacked size, read from the gzip trailer,
    # so the viewer can show how far a download has come.
    headers = {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
    try:
        with open(path, "rb") as f:
            f.seek(-4, 2)
            headers["X-Raw-Length"] = str(int.from_bytes(f.read(4), "little"))
    except OSError:
        pass
    return FileResponse(path, media_type="application/json", headers=headers)


app = FastAPI(title="Locator2", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def revalidate(request, call_next):
    # Browsers may keep copies but must check they are current, so a
    # reprocessed board or an updated viewer shows up straight away.
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "no-cache")
    # A secret board's key is in the page address: never send it to other sites as a referrer.
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def summary(b, key=""):
    return {"slug": b["slug"], "title": b["title"], "nets": b["nets"], "holes": b["holes"],
            "layers": json.loads(b["layers"] or "[]"), "width": b["width"], "height": b["height"],
            "protected": bool(b["protected"]), "url": b["url"] or "", "description": b["description"] or "",
            # the real stack-up, also for protected boards that publish only two layers
            "copper_layers": b["copper_layers"] or len(json.loads(b["layers"] or "[]")),
            "schematic": schematic_url(b, key),
            # where the part names are in the schematic PDF, so the viewer can open it at a part
            "schematic_index": bool(store.schematic_pdf(b["slug"])),
            # a link to the board's export, when the admin allows downloads
            "download": f"api/boards/{b['slug']}/download" + (f"?key={key}" if key else "") if b["downloadable"] else ""}


def schematic_url(b, key=""):
    link = store.schematic_link(b)
    if key and link.startswith("api/"):
        link += "?key=" + key
    return link


@app.get("/api/site")
def site():
    return store.site_settings()


@app.get("/api/boards")
def boards():
    return [summary(b) for b in store.list_boards(public_only=True)]


@app.get("/api/boards/{slug}")
def board(slug: str, key: str = ""):
    b = store.get_board(slug) if store.SLUG_RE.match(slug) else None
    if not b or b["status"] != "ready" or not store.can_see(b, key):
        raise HTTPException(404, "no such board")
    return summary(b, key if b["public"] == store.SECRET else "")


@app.get("/api/boards/{slug}/geometry")
def geometry(slug: str, key: str = ""):
    board(slug, key)
    store.count_open(slug)          # each time the viewer loads the board; the admin's preview is not counted
    return gzip_response(store.geometry_path(slug))


@app.get("/api/boards/{slug}/silk")
def silk(slug: str, key: str = ""):
    board(slug, key)
    path = store.silk_path(slug)
    if not path.exists():
        raise HTTPException(404, "this board has no silkscreen")
    return gzip_response(path)


@app.get("/api/boards/{slug}/image/{side}")
def image(slug: str, side: str, key: str = ""):
    board(slug, key)
    path = store.image_path(slug, side) if side in ("top", "bottom") else None
    if path is None or not path.exists():
        raise HTTPException(404, "this board has no such picture")
    return FileResponse(path, media_type="image/png")


@app.get("/api/boards/{slug}/thumb")
def thumbnail(slug: str, key: str = ""):
    board(slug, key)
    path = store.picture_file(slug) or store.thumb_path(slug)       # a picture given by hand comes first
    if not path.exists():
        path = store.image_path(slug, "top")        # picture boards: their own picture
    if not path.exists():
        raise HTTPException(404, "this board has no picture yet")
    return FileResponse(path, media_type=store.FILE_TYPES.get(path.suffix[1:], "image/png"),
                        headers={"X-Content-Type-Options": "nosniff"})


@app.get("/api/boards/{slug}/download")
def download(slug: str, key: str = ""):
    """The board as a Locator2 export, for another site to import: full for boards shown with traces,
    pads only (a repair export) for protected ones. Only for boards the admin made downloadable."""
    b = store.get_board(board(slug, key)["slug"])
    if not b["downloadable"]:
        raise HTTPException(404, "this board cannot be downloaded")
    response = export_response(slug)
    store.count_download(slug)      # visitors' downloads only; the admin's own exports are not counted
    return response


def export_response(slug):
    fd, path = tempfile.mkstemp(suffix=".zip", dir=store.DATA)
    try:
        with os.fdopen(fd, "wb") as fh:
            name = store.export_download(slug, fh)
    except Exception as e:
        os.unlink(path)
        if isinstance(e, ValueError):
            raise HTTPException(503, str(e))
        raise
    return FileResponse(path, media_type="application/zip", filename=name,
                        background=BackgroundTask(os.unlink, path))


@app.get("/api/boards/{slug}/schematic")
def schematic(slug: str, key: str = ""):
    board(slug, key)
    path = store.schematic_file(slug)
    if path is None:
        raise HTTPException(404, "this board has no schematic file")
    name = store.get_board(slug)["schematic_name"] or f"{slug}-schematic{path.suffix}"
    return FileResponse(path, media_type=store.FILE_TYPES[path.suffix[1:]], filename=name,
                        content_disposition_type="inline", headers={"X-Content-Type-Options": "nosniff"})


@app.get("/api/boards/{slug}/schematic-index")
def schematic_index(slug: str, key: str = ""):
    board(slug, key)
    path = store.schematic_index(slug)
    if path is None:
        raise HTTPException(404, "this board has no schematic PDF")
    return FileResponse(path, media_type="application/json")


app.include_router(api.router(board))
mcp_server.attach(app, mcp_server.server(board, boards))

app.mount("/", StaticFiles(directory=WEB, html=True), name="web")

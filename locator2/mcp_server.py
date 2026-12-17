"""The lookups as an MCP server, at /mcp on the public site: the same answers as api.py, as tools.

Read-only and without login or sessions. It sees what a visitor sees: public boards, and a secret
board when the question carries its key.
"""
import json
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from . import api, lookup

INSTRUCTIONS = """Circuit board data for repair: which pins every net connects, where those pins are, and the copper between two pins.
Look things up here instead of answering from memory: boards differ between revisions. Start with list_boards.

- Places are in words ("bottom row, 5th of 21 from the right") and hold for the board as the site first shows it. Ask how the board lies in front of the person, and pass turn (clockwise degrees) when it lies another way. Give the part, the place and the pin number together.
- "doubts": the board's netlist and its copper disagree about the pins named there. Say so, and have them checked with a meter or the schematic. Do not pick a side.
- Nets follow the copper. An "unnamed net" is a real connection without a name. Connections through resistors, ferrites or chips are separate nets: look the part up to go on at its other side.
- Where a board has no pin numbers, give the place and do not work out a number.
- Some boards are drawn to a wrong scale: do not give distances in millimetres.
- "see_it" opens the board in a browser with that net, pin or part shown. Pass it on.
- The data may be wrong and the board may have been changed. A meter decides."""

Board = Annotated[str, Field(description="The board's slug from list_boards, for example a4000t-rev-4")]
Turn = Annotated[Literal[0, 90, 180, 270], Field(description="How far the board in front of the person is turned clockwise from how the site first shows it")]
Key = Annotated[str, Field(description="Only for a secret board: the key from its link")]


def server(visible, boards):
    """visible(slug, key): a board's summary or a 404, as for the web addresses; boards(): the public list."""
    mcp = MCPServer("locator2", title="Locator2 circuit boards", instructions=INSTRUCTIONS)

    def tool(title):
        return mcp.tool(title=title, structured_output=False,
                        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))

    def text(body):
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    def answer(ctx, board, key, turn, make, link=None):
        try:
            return text(api.ask(visible, api.site_address(ctx.request_context.request), board, key, turn, make, link))
        except api.Problem as e:
            near = e.body.get("did_you_mean")
            raise ToolError(e.body["error"] + (f". Did you mean: {', '.join(near)}?" if near else ""))

    @tool("List boards")
    def list_boards() -> str:
        """The boards on this site, with the slug the other tools need. Boards with data "pictures" have no nets or pins."""
        return text([{"board": b["slug"], "title": b["title"], "data": "nets" if b["copper_layers"] else "pictures",
                      **({"description": b["description"]} if b["description"] else {}),
                      **({"protected": "pads only, no paths"} if b["protected"] else {})} for b in boards()])

    @tool("What data a board has")
    def about_board(ctx: Context, board: Board, key: Key = "") -> str:
        """What is known about a board: pin numbers or not, full copper or pads only, how many doubts."""
        return answer(ctx, board, key, 0, lookup.about)

    @tool("Search a board")
    def search_board(ctx: Context, board: Board, text: Annotated[str, Field(description="Part of a net name, part name or value")],
                     key: Key = "") -> str:
        """Find nets and parts by part of a name. Case, underscores and slashes do not matter: sterm finds _STERM."""
        return answer(ctx, board, key, 0, lambda b: lookup.search(b, text[:60]))

    @tool("Where a net goes")
    def get_net(ctx: Context, board: Board, net: Annotated[str, Field(description="A net name such as _STERM, or the number of an unnamed net")],
                turn: Turn = 0, limit: Annotated[int, Field(ge=1, le=1000, description="Most pins to list; GND and +5V have hundreds")] = lookup.MAX_LIST,
                key: Key = "") -> str:
        """Every pin on a net, each with its place on its part."""
        return answer(ctx, board, key, turn, lambda b: lookup.net(b, net, turn, limit), api.net_link)

    @tool("What a pin is on")
    def get_pin(ctx: Context, board: Board, pin: Annotated[str, Field(description="PART.PIN, for example U300.4")],
                turn: Turn = 0, key: Key = "") -> str:
        """One pin: its net, its place, the pins beside it, where its part is, and where else the net goes."""
        return answer(ctx, board, key, turn, lambda b: lookup.pin(b, pin, turn), api.pin_link)

    @tool("All pins of a part")
    def get_part(ctx: Context, board: Board, part: Annotated[str, Field(description="A part name, for example U300")],
                 turn: Turn = 0, key: Key = "") -> str:
        """A part: its place on the board, where pin 1 is, and all its pins with their nets."""
        return answer(ctx, board, key, turn, lambda b: lookup.part(b, part, turn), api.part_link)

    @tool("Where a board's data is in doubt")
    def list_doubts(ctx: Context, board: Board, key: Key = "") -> str:
        """Every pin the board's netlist and its copper disagree about."""
        return answer(ctx, board, key, 0, lookup.doubts)

    @tool("Nets two parts share")
    def shared_nets(ctx: Context, board: Board, part_a: str, part_b: str, key: Key = "") -> str:
        """The nets two parts have in common, with the pins on each."""
        return answer(ctx, board, key, 0, lambda b: lookup.shared(b, part_a, part_b))

    @tool("The copper between two pins")
    def find_path(ctx: Context, board: Board, from_pin: Annotated[str, Field(description="PART.PIN")],
                  to_pin: Annotated[str, Field(description="PART.PIN")], turn: Turn = 0, key: Key = "") -> str:
        """The way between two pins of one net, layer by layer with the vias between: for finding a broken track."""
        return answer(ctx, board, key, turn, lambda b: lookup.path(b, from_pin, to_pin, turn), api.pin_link)

    return mcp


def attach(app, mcp):
    """Serve it at /mcp of a FastAPI app. No sessions: any request can go to any worker, and a restart loses nothing."""
    # The check on host names guards servers on people's own machines. This one is public, read-only and knows no
    # visitor from another, and it cannot know what addresses the proxy in front of it answers to.
    inner = mcp.streamable_http_app(stateless_http=True, json_response=True, max_request_body_size=64 * 1024,
                                    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    app.router.routes.extend(inner.routes)
    outer = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a):
        async with outer(a) as state, mcp.session_manager.run():
            yield state
    app.router.lifespan_context = lifespan

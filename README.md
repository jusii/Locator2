# Locator2

A web site for repairing circuit boards. Upload a board's Gerber files (or a
KiCad board), and anyone with a browser can click a pad, hole or trace and see
every place on the board that is connected to it, find parts by name, and read
net names right on the pads.

It was made for repairing Amiga boards, where the question is always "where
else does this pin go?", but it works for any board you have Gerbers for.

## What it does

**On the public site**

- A gallery of the boards, with a picture of each, a filter box and links to
  each board's project page and schematics.
- Click any copper: the whole net lights up on all layers, with its name and
  the parts on it. Search nets by name.
- Pick a part and press "Show in schematics": the board's schematic PDF opens
  in a window of its own at that part, its name marked, with every place it
  is drawn one click apart. Works for PDFs exported from a CAD program (text
  in the PDF); scanned schematics have no text to find.
- Tick "Multiclick" (or Ctrl+click) to light several nets at once, each in a
  colour of its own, with the parts that sit on more than one of them. The colours are
  chosen so they never match the copper under them.
- Zoom in far enough and the net name is written in every pad.
- Find a part by name to list its pins with their nets, where the board's files
  give pin numbers. Click a pin in the list to light its net up; Multiclick and
  Ctrl+click work there too.
- Find components by name (`U107`, `D191`), or browse them by kind. The count
  shows how many sit on the side you are looking at.
- Flip the board to see the bottom, switch layers and silkscreen on and off,
  pick a colour theme. Links can point straight at a net or a part
  (`?board=a3000#net=12`, several nets `#net=12;40`, `#comp=U107`,
  `#name=_RESET`).
- Ask by web address, for AI assistants and scripts: see below.

**In the admin site**

- Add boards from:
  - **Gerber zip**: the copper layers and the drill file. A Sprint Layout
    `.lay6` file adds net names and components; a pick-and-place list adds
    component positions when there is no layout file.
  - **KiCad**: the `.kicad_pcb` file or the zipped project folder. Nets and
    components come from the board file. Fill all zones before saving.
  - **Pictures only**: a zip in the format of the older component locator
    (`TopView.png`, `BottomView.png`, `components.txt`, optional
    `config.inc.php`). Parts can be located, nothing else.
- Rename nets and parts by hand in the viewer. The names survive reprocessing
  and new uploads of the same board.
- **Protected boards** ("Pads only") publish pads and holes, but no traces,
  pours or inner layers. Use it for boards whose layout must not be copied.
  The net list itself is still visible.
- Give each board a picture of its own for the gallery, and a schematic
  (uploaded PDF or image, or a link).
- **Move boards between Locator2 sites**:
  - *Export full*: the board's source files, hand-made names, picture,
    schematic and settings. The receiving site processes the board itself.
  - *Export for repair*: only what a protected board publishes. There are no
    Gerbers or layout files in it, so the receiving site cannot show traces or
    turn the board back into a full one, whatever it does. Good for sharing
    repair data without sharing manufacturing data.
  - *Download for visitors* (off by default, per board): visitors get a
    Download link and can keep the board or import it on their own Locator2
    site, so the data never depends on one site staying up. A board shown with
    traces gives its full export; a protected board only its repair export.

## Running it with Docker

The easiest way to run your own Locator2 site. A ready image is built for PCs
(amd64) and ARM boxes such as a Raspberry Pi or many NAS units (arm64).

Save [docker-compose.yml](docker-compose.yml) in a folder of its own, then in
that folder:

```sh
docker compose up -d
docker compose exec locator2 python -m locator2.cli set-password
```

The public site is then on port **8080** and the admin site on port **8081**.
Keep the admin site on your own network: never open it to the internet. For a
public site, put a reverse proxy with HTTPS in front of port 8080 (see step 7
below; it works the same with Docker).

Everything Locator2 keeps (database, boards, the hashed admin password) is in
the Docker volume `locator2-data`, so it survives updates.

Update to the newest version:

```sh
docker compose pull
docker compose up -d
```

Back up the data into a folder `locator2-backup`:

```sh
docker cp locator2:/data ./locator2-backup
```

Without Compose, the same in one command:

```sh
docker run -d --name locator2 --restart unless-stopped \
    -p 8080:8080 -p 8081:8081 -v locator2-data:/data ghcr.io/chuckygang/locator2
docker exec -it locator2 python -m locator2.cli set-password
```

To build the image yourself, run `docker build -t locator2 .` in a copy of
this repository.

## Installation

These steps set up a server from scratch, without Docker. They were made on **Ubuntu 26.04
LTS** with Python 3.14, and work the same on any recent Debian or Ubuntu. Run
them as a user with `sudo`.

Locator2 runs as two small web services:

| Service           | Port | Who may reach it                                  |
|-------------------|------|---------------------------------------------------|
| `locator2-public` | 8080 | everyone (put a reverse proxy with HTTPS in front) |
| `locator2-admin`  | 8081 | **only you**: never expose it to the internet     |

The admin site has a password, but it is meant to stay on your own network or
behind a VPN as well.

### 1. Packages

```sh
sudo apt update
sudo apt install -y git python3 python3-venv
```

Everything else (FastAPI, gerbonara, shapely, numpy) is installed into the
program's own Python environment in step 3.

### 2. A user and folders

The services run as their own user with no login and no home directory. The
program goes in `/opt/locator2`; boards, settings and the database go in
`/var/lib/locator2`.

```sh
sudo useradd --system --no-create-home --shell /usr/sbin/nologin locator2
sudo git clone https://github.com/ChuckyGang/Locator2.git /opt/locator2
sudo mkdir -p /var/lib/locator2
sudo chown locator2:locator2 /var/lib/locator2
sudo chmod 750 /var/lib/locator2
```

### 3. The Python environment

```sh
sudo python3 -m venv /opt/locator2/.venv
sudo /opt/locator2/.venv/bin/pip install -r /opt/locator2/requirements.txt
```

### 4. The admin password

```sh
cd /opt/locator2
sudo -u locator2 env LOCATOR2_DATA=/var/lib/locator2 \
     /opt/locator2/.venv/bin/python -m locator2.cli set-password
```

Use at least 8 characters. Change it later under **Settings** in the admin, or run
the same command again (also the way back in if it is forgotten).
Until a password is set, the admin login page says so and lets no one in.

After logging in, open **Settings** and enter the public site's address
(for example `https://boards.example.org`): secret board links are then copied
whole, ready to send. The same page sets the front page heading, the line under
it and the colours boards open in for first-time visitors.

### 5. The services

```sh
sudo cp /opt/locator2/deploy/locator2-*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now locator2-public locator2-admin
systemctl status locator2-public locator2-admin
```

The services run with a read-only view of the system and can write only to
`/var/lib/locator2` (see the `.service` files).

Check that both answer:

```sh
curl -I http://localhost:8080/
curl -I http://localhost:8081/login
```

Now open `http://<server>:8081/` from your own network, log in and upload a
board. Processing takes from a few seconds to a couple of minutes for a big
four-layer board; the admin page refreshes itself until the board is ready.
Then it shows up on `http://<server>:8080/`.

### 6. Keep the admin site private

Both services listen on all addresses. Only port 8080 may be reachable from
the internet. If the server has a public address, use a firewall, for example
with `ufw` (replace the network with your own LAN or VPN range):

```sh
sudo ufw allow OpenSSH
sudo ufw allow from 192.168.1.0/24 to any port 8081 proto tcp   # admin: your network only
sudo ufw allow 8080/tcp                                          # or only from the proxy, see below
sudo ufw enable
```

If the reverse proxy runs on the same machine, you can instead make both
services listen on `127.0.0.1` only (change `--host 0.0.0.0` in the
`.service` files) and reach the admin site through an SSH tunnel:
`ssh -L 8081:localhost:8081 you@server`, then open `http://localhost:8081/`.

### 7. A reverse proxy with HTTPS

Put any reverse proxy in front of port 8080 and point your domain at it. Proxy
**only** the public site. The board data is sent already compressed, so leave
compression on the proxy as it is.

With **Caddy** (gets its certificate by itself):

```
locator.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

With **nginx** (certificate from certbot or similar):

```nginx
server {
    listen 443 ssl;
    server_name locator.example.com;
    ssl_certificate     /etc/letsencrypt/live/locator.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/locator.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

A proxy on another machine (a firewall appliance, for example) works the same
way, with the server's address instead of `127.0.0.1`. In that case, allow
port 8080 only from the proxy.

### Updating

```sh
sudo git -C /opt/locator2 pull
sudo /opt/locator2/.venv/bin/pip install -r /opt/locator2/requirements.txt
sudo cp /opt/locator2/deploy/locator2-*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart locator2-public locator2-admin
```

The database updates itself when the new version starts. Boards that are
already processed keep their data; when an update changes how boards are read,
click **Reprocess** on each board in the admin site to get the improvement.

For development there is also `deploy/push.sh user@host`, which copies your
working copy to a server set up as above and restarts the services.

### Backup

Everything Locator2 keeps is in `/var/lib/locator2`:

```
locator2.db            boards, settings, the admin password (hashed)
boards/<board>/src/    the files that were uploaded
boards/<board>/        processed data, names given by hand (names.json),
                       pictures and schematics
```

Back up that folder and you can restore everything. To move single boards to
another site, use **Export full** in the admin site instead.

### Running it on your own computer

For trying it out or working on the code, no services are needed:

```sh
git clone https://github.com/ChuckyGang/Locator2.git
cd Locator2
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m locator2.cli set-password       # data goes to ./var
.venv/bin/uvicorn locator2.admin:app --port 8081 &
.venv/bin/uvicorn locator2.public:app --port 8080
```

Run the tests with:

```sh
.venv/bin/python -m unittest discover -s tests
```

The extractor can also be run alone on a folder of Gerbers:

```sh
.venv/bin/python -m locator2.extract path/to/gerbers out.json.gz
```

## For AI assistants and scripts

The public site answers questions about its boards as JSON. Give an assistant the
site's address and `/llms.txt`, which tells it how to ask:

| Address (after `/api/boards/<board>/`) | Answer |
|---|---|
| `about` | what data the board has |
| `search?q=sterm` | nets and parts by part of a name |
| `nets/_STERM` | every pin on a net and where it sits |
| `pins/U300.4` | a pin's net, its place, the pins beside it, where else the net goes |
| `parts/U300` | a part with all its pins |
| `shared?a=U150&b=U300` | the nets two parts have in common |
| `path?from=U300.4&to=U150.73` | the copper between two pins, as layers and vias |
| `doubts` | the pins the board's files disagree about |
| `netlist.json` | the whole board |

Places are in words ("bottom row, 5th of 21 from the right"), as the site first
shows the board; `turn=90`, `180` or `270` gives them for a board turned clockwise.
Every answer links to the viewer. Where a board's netlist file and its copper
disagree, the answer says so under `doubts`.

The answers never hold more than the viewer shows: a protected board has no paths,
and a secret board needs its key. Boards added before this need a **Reprocess**.

The same lookups are an MCP server at `/mcp` on the public site, for assistants that
can connect to one. It needs no login and runs inside the public service. In Claude
Code, for example:

```sh
claude mcp add --transport http locator2 https://locator.example.com/mcp
```

Links into the viewer can also point at a pin (`#pin=U300.4`) and turn the board
(`?turn=90`).

## How it works

`locator2/extract.py` reads the copper layers with
[gerbonara](https://gitlab.com/gerbolyze/gerbonara), merges each layer's
copper into separate pieces with [shapely](https://shapely.readthedocs.io), and
joins pieces on different layers wherever a drill hole passes through both.
Each group of joined pieces is a net. Net and component names come from the
`.lay6` or KiCad file. The result is one compressed JSON file per board, drawn
in the browser by `web/index.html` (plain JavaScript and a canvas, no
framework). The two web services are FastAPI apps (`locator2/public.py`,
`locator2/admin.py`) sharing `locator2/store.py`, with SQLite as the database.

Routed slots in drill files are not handled yet, so a connection made only
through a slot is missed.

---

## A Note on Vibecoding

This project was developed through AI-assisted ("vibecoded") collaboration — the architecture, decisions, and direction came from a human; the implementation was written by an AI. Whether that makes the software more or less trustworthy is a fair question. The answer offered here is: judge it by what it does, read the source if you want, and check a net against the real board with a multimeter before you trust it with a repair.

---

## License

MIT License

Copyright (c) 2026 John Hertell

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

The schematic viewer uses [pdf.js](https://github.com/mozilla/pdf.js) (Apache
License 2.0), kept in `web/vendor/pdfjs/` with its license.

# VBVD Control - AI Handoff

> Read this handoff together with `app.py` before making changes in a new AI session.

Project path: `C:\Users\Admin\vanbinhvandao_bot`

Target: `https://play.vanbinhvandao.com/?lang=vi`

Transport: Python WebSocket only. Do not add Playwright or Chromium.

## Web app

The local dashboard is in `app.py` and uses only Python WebSockets, without Playwright or Chromium. The interface is Vietnamese and each opened alias runs in its own asyncio task, so multiple accounts can stay online at the same time.

It keeps each opened account connected,
shows the character profile received from the server, and provides an Auto
Farm button that sends the game's `auto` action (the same action used by the
`T` hotkey). It displays the current map and coordinates and provides a
per-account map travel selector that sends the game's `go` action.

Auto Farm has two buttons matching the game's modes: `Gần nhất` sends mode 1,
and `Tại chỗ` sends mode 2, followed by the game's own `auto` toggle. The
dashboard also reads the server profile counters for HP potions (`pills`) and
MP potions (`tonics`).

Each account card also has an explicit `Tắt Auto Farm` button, `Xóa profile
auto login`, and a safe `Về làng nhanh` flow. The flow turns off Auto Farm,
waits five seconds, refuses to leave while combat is active, sends the game's
`home` action, changes the selected HP/MP potion sizes, and returns to the last
farm coordinate after the server confirms the village snapshot.

Saved profiles reconnect automatically when the service starts or a WebSocket
connection drops. The current implementation selects the three HP/MP potion
sizes through the game's official `work/dose` action. It does not guess a
purchase payload for buying a full stock, because that could spend currency
incorrectly; buying is left to the game's own Supplies screen until its exact
purchase action is confirmed.

Start it with:

```powershell
py -m pip install -r requirements.txt
py -m uvicorn app:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765` in a browser. Saved credentials are encrypted in
`accounts.enc` using the local key in `accounts.key`; do not share either file.

The dashboard does not expose the saved password through its API. It only
returns the account alias and online status.

The app uses only the game's login, `hello`, `ping`, `auto`, and map `go` messages. It
does not automate combat, chat, purchases, or bypass CAPTCHA/rate limits.

## Render

`render.yaml` contains the Render Web Service configuration. Render Free can
run this WebSocket client without Playwright, but it is not suitable for
guaranteed 24/7 online status because free services may sleep or restart. The
local encrypted account files are also not durable across redeploys.

Use a paid persistent service or VPS for continuous operation. Do not commit
`accounts.enc` or `accounts.key` to a public repository.

## Command-line client

The script logs in through the site's WebSocket protocol, opens the world
connection, sends one health ping every 45 seconds, and reconnects with
exponential backoff. It does not perform gameplay actions.

## Run

Install the dependency:

```powershell
py -m pip install websockets
```

Use environment variables so credentials are not stored in the source file:

```powershell
$env:VBVD_ALIAS = "your-account"
$env:VBVD_PASSWORD = "your-password"
py .\keep_online.py
```

Or omit the variables and enter them interactively:

```powershell
py .\keep_online.py
```

Stop with `Ctrl+C`. The account must be permitted by the site's rules to stay
connected; the script does not bypass CAPTCHA, rate limits, or other controls.

## AI Handoff Summary

The app supports multiple independent asyncio/WebSocket accounts, automatic
relogin, encrypted profiles, Vietnamese mobile UI, Auto Farm mode 1 (`Gần
nhất`) and mode 2 (`Tại chỗ`), explicit Auto Farm off, 22 maps, map travel,
character/level/realm/coins/map/coordinates, HP stock (`pills`), and MP stock
(`tonics`).

The safe village flow turns Auto Farm off, waits five seconds, refuses while in
combat, sends `home`, changes potion size with `work/dose`, then returns to the
saved farm coordinates after the village snapshot.

The dashboard has separate HP/MP checkboxes and quantity fields (1-60). After
saving the refill settings, the service checks every 15 seconds and sends the
confirmed `buy remote` action only when both the character stock and shared
warehouse stock for that potion are empty. Manual purchase also accepts a
quantity from 1-60 and stops when funds are insufficient.

Confirmed actions:

```json
{"action":"mode","i":1}
{"action":"mode","i":2}
{"action":"auto"}
{"action":"home"}
{"action":"go","x":123,"y":456}
{"action":"work","cmd":"dose","i":0,"value":0}
{"action":"buy","cmd":"remote","i":0,"slot":0,"value":600}
{"action":"work","cmd":"store","i":5,"value":60}
{"action":"work","cmd":"take","i":5,"value":60}
```

API routes:

```text
GET    /
GET    /api/accounts
POST   /api/login
DELETE /api/accounts/{alias}
GET    /api/state/{alias}
POST   /api/auto/{alias}
POST   /api/auto/{alias}/{enabled}
POST   /api/farm/{alias}/{mode}
POST   /api/go/{alias}/{map_id}
POST   /api/refill/{alias}
POST   /api/stock/{alias}
```

Development test snapshot for `betrau2`:

```text
Character: Gấu
Level: Luyện Khí · Tầng 8
Coins: 7632
HP potions: 80
MP potions: 27
Map: Nguyên Thính Tùng
```

Never expose credentials in API responses. Do not commit `accounts.enc` or
`accounts.key`.

The current dashboard groups Auto Farm, refill, manual purchase, and map travel
into compact sections. Auto Farm uses two radio-style choices, and deleting a
profile is available from the trash icon in the account header.

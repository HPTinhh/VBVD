from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
import websockets
from pydantic import BaseModel

WS_URL = "wss://play.vanbinhvandao.com/"
ORIGIN = "https://play.vanbinhvandao.com"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
ROOT = Path(__file__).resolve().parent
STORE = ROOT / "accounts.enc"
KEY_FILE = ROOT / "accounts.key"
PING_SECONDS = 45

MAPS = [
    "Thê Hà", "Nguyên Thính Tùng", "Khe Lạc Anh", "Thung lũng Đoạn Bia",
    "Bến Hồng Liên", "Núi Long Miên", "Đồi Trà Vụ", "Đầm Nạp Y",
    "Hang Hồi Thanh", "Trấn Chiếu Xuyên", "Mỏ Phong Sa", "Hẻm Nghịch Lưu",
    "Thành Hà Lĩnh", "Hang Phục Long", "Hang Trầm Mặc", "Hang Ngẫu Tâm",
    "Hang Bách Mật", "Hang Lạn Kha", "Vực Vạn Đăng", "Đảo Lơ Lửng",
    "Vườn Giới Tử", "Lò Gốm Tỉnh Từ",
]
MAP_TARGETS = {
    0: {"x": 1000, "y": 2000}, 1: {"x": 25380, "y": 2460},
    2: {"x": 35930, "y": 3350}, 3: {"x": 46690, "y": 2340},
    4: {"x": 4440, "y": 2000}, 5: {"x": 70870, "y": 1160},
    6: {"x": 76510, "y": 2960}, 7: {"x": 86060, "y": 1760},
    8: {"x": 95600, "y": 1640}, 9: {"x": 104589, "y": 1500},
    10: {"x": 116090, "y": 1650}, 11: {"x": 127090, "y": 2650},
    12: {"x": 135640, "y": 1050}, 13: {"x": 147140, "y": 840},
    14: {"x": 155420, "y": 2230}, 15: {"x": 166000, "y": 1500},
    16: {"x": 177000, "y": 700}, 17: {"x": 186000, "y": 1500},
    18: {"x": 196350, "y": 1350}, 19: {"x": 207240, "y": 820},
    20: {"x": 217060, "y": 2140}, 21: {"x": 227100, "y": 680},
}
REALMS = ["Luyện Khí", "Trúc Cơ", "Kết Đan", "Nguyên Anh", "Hóa Thần", "Luyện Hư", "Hợp Thể", "Đại Thừa", "Chân Tiên", "Kim Tiên", "Thái Ất", "Đại La", "Đạo Tổ"]


def packet(action: str, **data: Any) -> str:
    return json.dumps({"action": action, "op": secrets.token_hex(16), **data}, ensure_ascii=False)


def crypto() -> Fernet:
    if not KEY_FILE.exists():
        KEY_FILE.write_bytes(Fernet.generate_key())
    return Fernet(KEY_FILE.read_bytes())


def load_accounts() -> list[dict[str, str]]:
    if not STORE.exists():
        return []
    try:
        return json.loads(crypto().decrypt(STORE.read_bytes()))
    except (InvalidToken, json.JSONDecodeError, OSError):
        return []


def save_accounts(accounts: list[dict[str, str]]) -> None:
    STORE.write_bytes(crypto().encrypt(json.dumps(accounts).encode()))


class AccountIn(BaseModel):
    alias: str
    password: str
    save: bool = True


class RefillIn(BaseModel):
    hp_size: int = 0
    mp_size: int = 0
    return_to_farm: bool = True
    hp_enabled: bool = False
    mp_enabled: bool = False
    hp_amount: int = 0
    mp_amount: int = 0


class StockIn(BaseModel):
    kind: str
    amount: int = 1


class Connection:
    def __init__(self, alias: str, password: str):
        self.alias, self.password = alias, password
        self.ws = None
        self.stop = False
        self.online = False
        self.status = "Chưa kết nối"
        self.data: dict[str, Any] = {"alias": alias, "auto": False}
        self.refill: RefillIn | None = None
        self.farm_position: dict[str, int] | None = None
        self.returning = False
        self.auto_refill_task: asyncio.Task | None = None
        self.task = asyncio.create_task(self.run())

    async def connect(self):
        self.status = "Đang đăng nhập"
        login = await self.request_entry("login")
        token = login.get("token")
        if not token:
            raise RuntimeError(str(login.get("error", "Không nhận được token đăng nhập")))
        slot = login.get("active") or (login.get("slots") or [{}])[0].get("slot") or 1
        channel = login.get("playing") or (login.get("slots") or [{}])[0].get("channel") or 1
        async with websockets.connect(WS_URL, origin=ORIGIN, additional_headers={"User-Agent": USER_AGENT}, open_timeout=15, close_timeout=5) as ws:
            self.ws = ws
            await ws.send(packet("hello", token=token, artsVersion=4, battleVersion=1, takeover=True, slot=slot, channel=channel, sight=None))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                message = await asyncio.wait_for(ws.recv(), max(1, deadline - time.monotonic()))
                if isinstance(message, bytes):
                    message = message.decode()
                self.apply(json.loads(message))
                if self.data.get("id") and self.data.get("profile"):
                    break
            if not self.data.get("id"):
                raise RuntimeError("Máy chủ chưa chấp nhận kết nối game")
            self.online = True
            self.status = "Đang online"
            if self.auto_refill_task:
                self.auto_refill_task.cancel()
            self.auto_refill_task = asyncio.create_task(self.auto_refill_loop())
            last_ping = time.monotonic()
            while not self.stop:
                try:
                    raw = await asyncio.wait_for(ws.recv(), 2)
                    if isinstance(raw, bytes):
                        raw = raw.decode()
                    self.apply(json.loads(raw))
                except asyncio.TimeoutError:
                    pass
                if time.monotonic() - last_ping >= PING_SECONDS:
                    await ws.send(packet("ping", i=int(time.time() * 1000), sight=None))
                    last_ping = time.monotonic()

    async def request_entry(self, command: str) -> dict[str, Any]:
        async with websockets.connect(WS_URL, origin=ORIGIN, additional_headers={"User-Agent": USER_AGENT}, open_timeout=15, close_timeout=5) as ws:
            await ws.send(packet("entry", cmd=command, alias=self.alias, password=self.password))
            raw = await asyncio.wait_for(ws.recv(), 15)
            if isinstance(raw, bytes):
                raw = raw.decode()
            return json.loads(raw)

    def apply(self, message: dict[str, Any]) -> None:
        if message.get("error"):
            self.status = str(message["error"])
            return
        if message.get("id") is not None:
            self.data.update({"id": message.get("id"), "account": message.get("account"), "channel": message.get("channel")})
        if isinstance(message.get("profile"), dict):
            self.data["profile"] = message["profile"]
        elif isinstance(message.get("patch"), dict):
            self.data.setdefault("profile", {}).update(message["patch"])
        if message.get("players"):
            player = next((x for x in message["players"] if x.get("id") == self.data.get("id")), None)
            if player:
                self.data["player"] = {**self.data.get("player", {}), **player}
        p = self.data.get("profile", {})
        self.data.update({
            "character": p.get("name", "Chưa có nhân vật"),
            "coins": p.get("coins", 0),
            "level": p.get("lv"),
            "realm": realm_name(p.get("lv")),
            "hp_potions": p.get("pills", 0),
            "mp_potions": p.get("tonics", 0),
            "farm_mode": p.get("mode", self.data.get("farm_mode", 1)),
        })
        player = self.data.get("player", {})
        if "auto" in player:
            self.data["auto"] = bool(player["auto"])
        if "x" in player:
            self.data["map"] = map_name(player["x"])
            self.data["position"] = {"x": round(player["x"]), "y": round(player.get("y", 0))}
            target = self.data.get("travel_target")
            if isinstance(target, int) and self.data["map"] == MAPS[target]:
                self.data["travel_status"] = f"Đã tới {MAPS[target]}"
            if self.returning and self.data["map"] == MAPS[0]:
                self.returning = False
                self.data["travel_status"] = "Đã về làng"
                if self.refill and self.refill.return_to_farm and self.farm_position:
                    asyncio.create_task(self._return_to_farm())
        if self.returning and self.data.get("map") == MAPS[0]:
            self.data["travel_status"] = "Đã về làng"
            self.returning = False

    async def send_auto(self) -> None:
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        await self.ws.send(packet("auto"))
        self.data["auto"] = not self.data.get("auto", False)

    async def set_auto(self, enabled: bool) -> None:
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        if bool(self.data.get("auto")) != enabled:
            await self.ws.send(packet("auto"))
            self.data["auto"] = enabled

    async def send_farm(self, mode: int) -> None:
        if mode not in (1, 2):
            raise RuntimeError("Chế độ Auto Farm không hợp lệ")
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        await self.ws.send(packet("mode", i=mode))
        self.data["farm_mode"] = mode
        await asyncio.sleep(0.4)
        await self.ws.send(packet("auto"))

    async def send_home(self, refill: RefillIn) -> None:
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        if self.data.get("auto"):
            await self.ws.send(packet("auto"))
            self.data["auto"] = False
        self.refill = refill
        player = self.data.get("player", {})
        if player.get("x") is not None:
            self.farm_position = {"x": round(player["x"]), "y": round(player.get("y", 0))}
        self.data["travel_status"] = "Đang tắt Auto Farm, chờ an toàn 5 giây"
        await asyncio.sleep(5)
        player = self.data.get("player", {})
        if player.get("foe") is not None or player.get("threat") or player.get("combat", 0) > time.time() * 1000:
            raise RuntimeError("Nhân vật vẫn đang giao chiến, chưa thể về làng")
        await self.ws.send(packet("home"))
        self.returning = True
        self.data["travel_status"] = "Đang về làng"

    async def set_refill_sizes(self, refill: RefillIn) -> None:
        if not self.ws or not self.online or refill.hp_size not in range(3) or refill.mp_size not in range(3):
            raise RuntimeError("Tài khoản chưa online hoặc loại bình không hợp lệ")
        await self.ws.send(packet("work", cmd="dose", i=0, value=refill.hp_size))
        await self.ws.send(packet("work", cmd="dose", i=1, value=refill.mp_size))
        self.data["hp_size"] = refill.hp_size
        self.data["mp_size"] = refill.mp_size

    def configure_refill(self, refill: RefillIn) -> None:
        if refill.hp_enabled and not 1 <= refill.hp_amount <= 60:
            raise RuntimeError("Số lượng HP phải từ 1 đến 60")
        if refill.mp_enabled and not 1 <= refill.mp_amount <= 60:
            raise RuntimeError("Số lượng MP phải từ 1 đến 60")
        self.refill = refill
        self.data["refill"] = {"hp_enabled": refill.hp_enabled, "mp_enabled": refill.mp_enabled,
                                "hp_amount": refill.hp_amount, "mp_amount": refill.mp_amount}

    async def buy_store_potions(self, request: StockIn) -> None:
        if request.kind not in ("hp", "mp") or not 1 <= request.amount <= 60:
            raise RuntimeError("Loại bình hoặc số lượng không hợp lệ (1-60)")
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        profile = self.data.get("profile", {})
        is_mp = request.kind == "mp"
        dose_index = int(profile.get("doses", [0, 0])[1 if is_mp else 0])
        medicine_index = dose_index * 2 + (1 if is_mp else 0)
        stock_key = ["pills", "tonics", "healM", "manaM", "healL", "manaL"][medicine_index]
        work_index = 5 + medicine_index
        price = [10, 35, 100][dose_index]

        current = int(profile.get(stock_key, 0) or 0)
        if current:
            await self.ws.send(packet("work", cmd="store", i=work_index, value=current))
            await asyncio.sleep(0.7)
        profile = self.data.get("profile", {})
        coins = int(profile.get("coins", 0) or 0)
        count = min(request.amount, coins // price)
        if count <= 0:
            raise RuntimeError("Không đủ linh thạch để mua")
        await self.ws.send(packet("buy", i=1 if is_mp else 0, cmd="remote", slot=dose_index, value=count * price))
        await asyncio.sleep(0.9)
        profile = self.data.get("profile", {})
        bought = int(profile.get(stock_key, 0) or 0)
        if bought:
            await self.ws.send(packet("work", cmd="store", i=work_index, value=bought))
            await asyncio.sleep(0.7)

        profile = self.data.get("profile", {})
        vault = int(profile.get("work", {}).get("vault", {}).get(stock_key, 0) or 0)
        take = min(60, vault)
        if take:
            await self.ws.send(packet("work", cmd="take", i=work_index, value=take))
            await asyncio.sleep(0.7)
        self.data["stock_status"] = f"Đã mua/gửi kho {request.kind.upper()}, rút {take} bình"

    async def _return_to_farm(self):
        await asyncio.sleep(1)
        if self.ws and self.online and self.farm_position:
            await self.ws.send(packet("go", **self.farm_position))
            self.data["travel_status"] = "Đã chọn cỡ bình, đang quay lại điểm farm"

    async def send_go(self, map_id: int) -> None:
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        target = MAP_TARGETS.get(map_id)
        if not target:
            raise RuntimeError("Map không hợp lệ")
        await self.ws.send(packet("go", **target))
        self.data["travel_target"] = map_id
        self.data["travel_status"] = f"Đang di chuyển tới {MAPS[map_id]}"

    async def run(self):
        delay = 3
        while not self.stop:
            try:
                await self.connect()
                delay = 3
            except Exception as exc:
                self.online = False
                self.status = str(exc)
                if "在線" in str(exc) or "online" in str(exc).lower():
                    return
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
            finally:
                if self.auto_refill_task:
                    self.auto_refill_task.cancel()
                    self.auto_refill_task = None
                self.ws = None
                self.online = False

    async def auto_refill_loop(self):
        while self.online and not self.stop:
            try:
                refill = self.refill
                if refill:
                    if refill.hp_enabled:
                        await self.buy_when_empty("hp", refill.hp_amount)
                    if refill.mp_enabled:
                        await self.buy_when_empty("mp", refill.mp_amount)
                await asyncio.sleep(15)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self.data["stock_status"] = f"Tự mua: {exc}"
                await asyncio.sleep(15)

    async def buy_when_empty(self, kind: str, amount: int) -> None:
        if not 1 <= amount <= 60 or not self.ws or not self.online:
            return
        profile = self.data.get("profile", {})
        is_mp = kind == "mp"
        dose_index = int(profile.get("doses", [0, 0])[1 if is_mp else 0])
        medicine_index = dose_index * 2 + (1 if is_mp else 0)
        stock_key = ["pills", "tonics", "healM", "manaM", "healL", "manaL"][medicine_index]
        vault = int(profile.get("work", {}).get("vault", {}).get(stock_key, 0) or 0)
        current = int(profile.get(stock_key, 0) or 0)
        if current or vault:
            return
        price = [10, 35, 100][dose_index]
        coins = int(profile.get("coins", 0) or 0)
        count = min(amount, coins // price)
        if count <= 0:
            return
        await self.ws.send(packet("buy", i=1 if is_mp else 0, cmd="remote", slot=dose_index, value=count * price))
        self.data["stock_status"] = f"Tự mua {count} bình {kind.upper()} khi túi và kho đã hết"

    async def close(self):
        self.stop = True
        if self.ws:
            await self.ws.close()
        self.task.cancel()


def realm_name(level: Any) -> str:
    if not isinstance(level, int):
        return "Chưa rõ"
    # The first 13 levels are Luyện Khí; the following realm blocks are four levels.
    if level < 13:
        return f"{REALMS[0]} · Tầng {level + 1}"
    index = 1 + min((level - 13) // 4, len(REALMS) - 2)
    return REALMS[index]


def map_name(x: Any) -> str:
    if not isinstance(x, (int, float)):
        return "Chưa rõ"
    if x < 2000:
        return MAPS[0]
    if 3320 <= x < 11320:
        return MAPS[4]
    if 14000 <= x < 22000:
        return MAPS[9]
    if x >= 14000:
        index = int((x - 14000) // 10000)
        return MAPS[max(0, min(index, len(MAPS) - 1))]
    return "Ngoài vùng bản đồ"


app = FastAPI()
connections: dict[str, Connection] = {}
loop: asyncio.AbstractEventLoop | None = None


@app.on_event("startup")
async def startup():
    global loop
    loop = asyncio.get_running_loop()
    # Reconnect saved profiles after a service restart. The encrypted store is
    # local to this service and never exposes passwords through the API.
    for saved in load_accounts():
        connections[saved["alias"]] = Connection(saved["alias"], saved["password"])


@app.get("/", response_class=HTMLResponse)
async def home():
    return HTMLResponse(INDEX_HTML)


@app.get("/api/accounts")
async def accounts():
    saved = {x["alias"] for x in load_accounts()}
    aliases = saved | set(connections)
    return [{"alias": alias, "online": alias in connections and connections[alias].online} for alias in sorted(aliases)]


@app.post("/api/login")
async def login(body: AccountIn):
    if body.alias in connections:
        await connections[body.alias].close()
    if body.save:
        accounts = [x for x in load_accounts() if x["alias"] != body.alias]
        accounts.append({"alias": body.alias, "password": body.password})
        save_accounts(accounts)
    connections[body.alias] = Connection(body.alias, body.password)
    return {"ok": True, "alias": body.alias}


@app.delete("/api/accounts/{alias}")
async def delete_account(alias: str):
    conn = connections.pop(alias, None)
    if conn:
        await conn.close()
    save_accounts([x for x in load_accounts() if x["alias"] != alias])
    return {"ok": True, "alias": alias}


@app.get("/api/state/{alias}")
async def state(alias: str):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    data = dict(conn.data)
    data["maps"] = MAPS
    data["status"] = conn.status
    data["online"] = conn.online
    return data


@app.post("/api/auto/{alias}")
async def auto(alias: str):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    try:
        await conn.send_auto()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "auto": conn.data["auto"]}


@app.post("/api/auto/{alias}/{enabled}")
async def set_auto(alias: str, enabled: bool):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    try:
        await conn.set_auto(enabled)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "auto": conn.data["auto"]}


@app.post("/api/farm/{alias}/{mode}")
async def farm(alias: str, mode: int):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    try:
        await conn.send_farm(mode)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "mode": mode}


@app.post("/api/refill/{alias}")
async def refill(alias: str, body: RefillIn):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    try:
        conn.configure_refill(body)
        await conn.send_home(body)
        await conn.set_refill_sizes(body)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "status": conn.data.get("travel_status")}


@app.post("/api/stock/{alias}")
async def stock(alias: str, body: StockIn):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    try:
        await conn.buy_store_potions(body)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "status": conn.data.get("stock_status")}


@app.post("/api/go/{alias}/{map_id}")
async def go(alias: str, map_id: int):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    try:
        await conn.send_go(map_id)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True, "map": MAPS[map_id]}


INDEX_HTML = r'''<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VBVD · Điều khiển tài khoản</title>
<style>
:root{color-scheme:dark;--bg:#08131b;--card:#102633;--line:#2b5263;--gold:#edc46c;--muted:#9bb5bf;--green:#70e3a0;--red:#ff9d9d}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 10% 0,#1d4858,#08131b 55%);font:15px system-ui;color:#edf7f8}main{max-width:1250px;margin:auto;padding:26px 18px}.head{display:flex;justify-content:space-between;align-items:end;margin-bottom:18px}.head h1{margin:0;color:var(--gold);font-size:27px}.head p{margin:4px 0 0;color:var(--muted)}.layout{display:grid;grid-template-columns:300px 1fr;gap:16px}.card,.account{background:#102633eF;border:1px solid var(--line);border-radius:16px;padding:17px;box-shadow:0 14px 38px #0005}h2,h3{margin:0 0 14px}.saved{display:grid;gap:7px;margin-bottom:16px}.saved button{font-size:13px;text-align:left}.accountgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:14px}.account header{display:flex;justify-content:space-between;gap:10px;align-items:start;margin-bottom:10px}.account header h2{margin:0;color:var(--gold)}.badge{padding:5px 8px;border-radius:99px;background:#293742;color:var(--muted);font-size:12px}.badge.online{background:#164c38;color:var(--green)}label{display:block;color:var(--muted);margin:10px 0 5px}input,select,button{width:100%;border:1px solid var(--line);border-radius:9px;background:#091923;color:#eef;padding:10px;font:inherit}button{cursor:pointer;background:#194456}button:hover{filter:brightness(1.18)}button.gold{background:#896225;border-color:#dfb653;color:#fff2c6;font-weight:700}.mini{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:12px 0}.fact{border:1px solid #244858;border-radius:9px;padding:9px;background:#0b1d28}.fact small{display:block;color:var(--muted);margin-bottom:3px}.value{color:#f8d987;font-weight:700;overflow-wrap:anywhere}.actions{display:grid;grid-template-columns:1fr 1fr;gap:8px}.travel{display:grid;grid-template-columns:1fr auto;gap:8px;margin-top:10px}.travel button{width:auto;padding-inline:16px}.position{color:var(--muted);font-size:12px;margin:10px 0}.notice{color:var(--muted);min-height:20px}.error{color:var(--red)}.empty{padding:35px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:14px}@media(max-width:760px){.layout{grid-template-columns:1fr}.head{align-items:start;flex-direction:column;gap:8px}.accountgrid{grid-template-columns:1fr}}
</style></head><body><main><header class="head"><div><h1>Vạn Binh Vấn Đạo</h1><p>Bảng điều khiển đa tài khoản · kết nối WebSocket nền</p></div><span id="clock"></span></header><div class="layout"><aside class="card"><h2>Thêm tài khoản</h2><div id="saved" class="saved"></div><form id="form"><label>Tên tài khoản</label><input id="alias" required autocomplete="username" placeholder="Ví dụ: betrau2"><label>Mật khẩu</label><input id="password" type="password" required autocomplete="current-password"><label><input id="save" type="checkbox" checked style="width:auto"> Lưu tài khoản mã hóa</label><button class="gold" type="submit">Đăng nhập và giữ online</button></form><p id="notice" class="notice"></p></aside><section><div id="accounts" class="accountgrid"><div class="empty">Chưa có tài khoản đang chạy.</div></div></section></div></main><script>
const MAPS=['Thê Hà','Nguyên Thính Tùng','Khe Lạc Anh','Thung lũng Đoạn Bia','Bến Hồng Liên','Núi Long Miên','Đồi Trà Vụ','Đầm Nạp Y','Hang Hồi Thanh','Trấn Chiếu Xuyên','Mỏ Phong Sa','Hẻm Nghịch Lưu','Thành Hà Lĩnh','Hang Phục Long','Hang Trầm Mặc','Hang Ngẫu Tâm','Hang Bách Mật','Hang Lạn Kha','Vực Vạn Đăng','Đảo Lơ Lửng','Vườn Giới Tử','Lò Gốm Tỉnh Từ'];let aliases=[];const $=id=>document.getElementById(id);const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function api(u,o){let r=await fetch(u,o),x=await r.json();if(!r.ok)throw Error(x.detail||'Máy chủ báo lỗi');return x}
 async function refreshAccounts(){let xs=await api('/api/accounts');aliases=xs.map(x=>x.alias);$('saved').innerHTML=xs.length?'<h3>Tài khoản đã lưu</h3>'+xs.map(x=>`<button type="button" onclick="useSaved('${esc(x.alias)}')">${esc(x.alias)} ${x.online?'· đang online':''}</button>`).join(''):'';$('accounts').innerHTML=xs.length?xs.map(x=>card(x.alias)).join(''):'<div class="empty">Chưa có tài khoản đang chạy.</div>';for(const x of xs){let c=$('card-'+x.alias);if(c&&!$('farm-off-'+x.alias)){let b=document.createElement('button');b.id='farm-off-'+x.alias;b.textContent='Tắt Auto Farm';b.onclick=()=>farmOff(x.alias);c.querySelector('.travel')?.before(b)}if(c&&!$('stock-cycles-'+x.alias)){let row=document.createElement('div');row.className='travel';row.innerHTML=`<input id="stock-cycles-${esc(x.alias)}" type="number" min="1" max="10" value="1" aria-label="Số vòng tích bình"><button onclick="stock('${esc(x.alias)}','hp')">Tích HP</button><button onclick="stock('${esc(x.alias)}','mp')">Tích MP</button>`;c.querySelector('.danger')?.before(row)}poll(x.alias)}}
 window.useSaved=async a=>{let p=prompt('Nhập mật khẩu cho '+a);if(p){await login(a,p,true)}};function card(a){return `<article class="account" id="card-${esc(a)}"><header><h2>${esc(a)}</h2><span id="badge-${esc(a)}" class="badge">Đang chờ</span></header><div class="mini"><div class="fact"><small>Nhân vật</small><div id="character-${esc(a)}" class="value">-</div></div><div class="fact"><small>Linh thạch</small><div id="coins-${esc(a)}" class="value">-</div></div><div class="fact"><small>Cấp độ</small><div id="level-${esc(a)}" class="value">-</div></div><div class="fact"><small>Cảnh giới</small><div id="realm-${esc(a)}" class="value">-</div></div><div class="fact"><small>Map hiện tại</small><div id="map-${esc(a)}" class="value">-</div></div><div class="fact"><small>Auto Farm</small><div id="auto-${esc(a)}" class="value">-</div></div><div class="fact"><small>Bình HP</small><div id="hp-${esc(a)}" class="value">-</div></div><div class="fact"><small>Bình MP</small><div id="mp-${esc(a)}" class="value">-</div></div></div><div id="pos-${esc(a)}" class="position">Vị trí: -</div><div class="actions"><button id="farm-near-${esc(a)}" class="gold" disabled onclick="farm('${esc(a)}',1)">Gần nhất</button><button id="farm-here-${esc(a)}" class="gold" disabled onclick="farm('${esc(a)}',2)">Tại chỗ</button></div><div class="travel"><select id="travel-${esc(a)}">${MAPS.map((m,i)=>`<option value="${i}">${i+1}. ${m}</option>`).join('')}</select><button onclick="goMap('${esc(a)}')">Đi tới map</button></div><div class="travel"><select id="hp-size-${esc(a)}"><option value="0">HP nhỏ</option><option value="1">HP vừa</option><option value="2">HP lớn</option></select><select id="mp-size-${esc(a)}"><option value="0">MP nhỏ</option><option value="1">MP vừa</option><option value="2">MP lớn</option></select></div><button class="gold" onclick="refill('${esc(a)}')">Về làng nhanh và bổ sung bình</button><button class="danger" onclick="removeAccount('${esc(a)}')">Xóa profile auto login</button><p id="status-${esc(a)}" class="notice">Đang chờ kết nối...</p></article>`}
  function draw(x){let a=x.alias,s=x.online?'Đang online':'Ngoại tuyến',b=$('badge-'+a);if(!b)return;b.textContent=s;b.className='badge '+(x.online?'online':'');$('character-'+a).textContent=x.character||'-';$('coins-'+a).textContent=Number(x.coins||0).toLocaleString('vi-VN');$('level-'+a).textContent=x.level==null?'-':x.level;$('realm-'+a).textContent=x.realm||'-';$('map-'+a).textContent=x.map||'-';$('auto-'+a).textContent=x.auto?`Đang bật · ${x.farm_mode===2?'Tại chỗ':'Gần nhất'}`:'Đang tắt';$('hp-'+a).textContent=Number(x.hp_potions||0).toLocaleString('vi-VN');$('mp-'+a).textContent=Number(x.mp_potions||0).toLocaleString('vi-VN');$('pos-'+a).textContent=x.position?`Vị trí: X ${x.position.x} · Y ${x.position.y}`:'Vị trí: chưa nhận';$('status-'+a).textContent=x.travel_status||x.status||'';$('status-'+a).className='notice '+(x.online?'':'error');$('farm-near-'+a).disabled=!x.online;$('farm-here-'+a).disabled=!x.online;if($('farm-off-'+a))$('farm-off-'+a).disabled=!x.online||!x.auto;if(x.map){let i=MAPS.indexOf(x.map);if(i>=0)$('travel-'+a).value=i}}
 async function poll(a){try{draw(await api('/api/state/'+encodeURIComponent(a)))}catch(e){let s=$('status-'+a);if(s)s.textContent=e.message}}async function login(a,p,save){try{await api('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({alias:a,password:p,save})});$('notice').textContent='Đã mở kết nối cho '+a;await refreshAccounts()}catch(e){$('notice').textContent=e.message;$('notice').className='notice error'}};window.stock=async(a,k)=>{let n=Math.max(1,Math.min(10,+$('stock-cycles-'+a).value||1));try{await api('/api/stock/'+encodeURIComponent(a),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:k,cycles:n})});poll(a)}catch(e){alert(e.message)}}
  $('form').onsubmit=e=>{e.preventDefault();login($('alias').value.trim(),$('password').value,$('save').checked)};window.farm=async(a,m)=>{try{await api('/api/farm/'+encodeURIComponent(a)+'/'+m,{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.farmOff=async a=>{try{await api('/api/auto/'+encodeURIComponent(a)+'/false',{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.refill=async a=>{try{await api('/api/refill/'+encodeURIComponent(a),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hp_size:+$('hp-size-'+a).value,mp_size:+$('mp-size-'+a).value,return_to_farm:true})});poll(a)}catch(e){alert(e.message)}};window.removeAccount=async a=>{if(!confirm('Xóa profile auto login của '+a+' và đóng kết nối?'))return;await api('/api/accounts/'+encodeURIComponent(a),{method:'DELETE'});refreshAccounts()};window.goMap=async a=>{let i=$('travel-'+a).value;try{await api('/api/go/'+encodeURIComponent(a)+'/'+i,{method:'POST'});$('status-'+a).textContent='Đã gửi lệnh di chuyển tới '+MAPS[i]+'; đang chờ server cập nhật vị trí';poll(a)}catch(e){alert(e.message)}};setInterval(()=>aliases.forEach(poll),2500);setInterval(()=>$('clock').textContent=new Date().toLocaleTimeString('vi-VN'),1000);refreshAccounts();
 </script></body></html>'''

# Compact dashboard override. Keeping the markup here avoids a separate frontend build.
INDEX_HTML = r'''<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VBVD Control</title><style>
:root{color-scheme:dark;--bg:#08131b;--card:#102633;--line:#2b5263;--gold:#edc46c;--muted:#9bb5bf;--green:#70e3a0;--red:#ff9d9d}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 10% 0,#1d4858,#08131b 55%);font:15px system-ui;color:#edf7f8}main{max-width:1240px;margin:auto;padding:24px 16px}.head{display:flex;justify-content:space-between;margin-bottom:16px}.head h1{margin:0;color:var(--gold);font-size:27px}.muted,label,small{color:var(--muted)}.layout{display:grid;grid-template-columns:280px 1fr;gap:16px}.card,.account{background:#102633ed;border:1px solid var(--line);border-radius:16px;padding:16px;box-shadow:0 14px 38px #0005}h2,h3{margin:0 0 12px}.saved{display:grid;gap:7px;margin-bottom:14px}.saved button{text-align:left}input,select,button{width:100%;border:1px solid var(--line);border-radius:9px;background:#091923;color:#eef;padding:10px;font:inherit}button{cursor:pointer;background:#194456}button:hover{filter:brightness(1.15)}button.gold{background:#896225;border-color:#dfb653;font-weight:700}.accountgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(350px,1fr));gap:14px}.account header{display:flex;justify-content:space-between;align-items:start}.account header h2{color:var(--gold)}.badge{padding:5px 8px;border-radius:99px;background:#293742;color:var(--muted);font-size:12px}.badge.online{background:#164c38;color:var(--green)}.mini{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin:12px 0}.fact{border:1px solid #244858;border-radius:9px;padding:8px;background:#0b1d28}.fact small{display:block;margin-bottom:3px}.value{color:#f8d987;font-weight:700;overflow-wrap:anywhere}.section{border-top:1px solid #244858;margin-top:14px;padding-top:12px}.section h3{font-size:14px;color:var(--gold)}.actions,.travel,.dose,.checkrow{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}.travel{grid-template-columns:1fr auto}.travel button{width:auto}.checkrow{align-items:center}.checkrow label{margin:0}.checkrow input{width:auto}.icon{width:auto;padding:6px 10px;background:#512e38;border-color:#91505b}.status{min-height:20px;color:var(--muted)}.error{color:var(--red)}@media(max-width:760px){.layout{grid-template-columns:1fr}.mini{grid-template-columns:repeat(2,1fr)}.accountgrid{grid-template-columns:1fr}}
</style></head><body><main><header class="head"><div><h1>Vạn Binh Vấn Đạo</h1><div class="muted">Bảng điều khiển gọn · <span id="clock"></span></div></div></header><div class="layout"><aside class="card"><h2>Mở tài khoản</h2><div id="saved" class="saved"></div><form id="form"><label>Tên tài khoản</label><input id="alias" required autocomplete="username" placeholder="Ví dụ: betrau2"><label>Mật khẩu</label><input id="password" type="password" required autocomplete="current-password"><label><input id="save" type="checkbox" checked style="width:auto"> Lưu profile mã hóa</label><button class="gold" type="submit">Đăng nhập và giữ online</button></form><p id="notice" class="status"></p></aside><section id="accounts" class="accountgrid"><div class="card">Chưa có tài khoản đang chạy.</div></section></div></main><script>
const MAPS=['Thê Hà','Nguyên Thính Tùng','Khe Lạc Anh','Thung lũng Đoạn Bia','Bến Hồng Liên','Núi Long Miên','Đồi Trà Vụ','Đầm Nạp Y','Hang Hồi Thanh','Trấn Chiếu Xuyên','Mỏ Phong Sa','Hẻm Nghịch Lưu','Thành Hà Lĩnh','Hang Phục Long','Hang Trầm Mặc','Hang Ngẫu Tâm','Hang Bách Mật','Vực Vạn Đăng','Đảo Lơ Lửng','Vườn Giới Tử','Lò Gốm Tỉnh Từ'];let aliases=[];const $=id=>document.getElementById(id);const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function api(u,o){let r=await fetch(u,o),x=await r.json();if(!r.ok)throw Error(x.detail||'Máy chủ báo lỗi');return x}
async function refresh(){let xs=await api('/api/accounts');aliases=xs.map(x=>x.alias);$('saved').innerHTML=xs.length?'<h3>Profiles</h3>'+xs.map(x=>`<button type="button" onclick="useSaved('${esc(x.alias)}')">${esc(x.alias)} ${x.online?'· online':''}</button>`).join(''):'';$('accounts').innerHTML=xs.length?xs.map(x=>card(x.alias)).join(''):'<div class="card">Chưa có tài khoản đang chạy.</div>';xs.forEach(x=>poll(x.alias))}
window.useSaved=async a=>{let p=prompt('Nhập mật khẩu cho '+a);if(p)login(a,p,true)};function card(a){return `<article class="account" id="card-${esc(a)}"><header><h2>${esc(a)}</h2><div><span id="badge-${esc(a)}" class="badge">Đang chờ</span> <button class="icon" title="Xóa profile" aria-label="Xóa profile" onclick="removeAccount('${esc(a)}')">X</button></div></header><div class="mini"><div class="fact"><small>Nhân vật</small><div id="character-${esc(a)}" class="value">-</div></div><div class="fact"><small>Linh thạch</small><div id="coins-${esc(a)}" class="value">-</div></div><div class="fact"><small>Cấp độ</small><div id="level-${esc(a)}" class="value">-</div></div><div class="fact"><small>Cảnh giới</small><div id="realm-${esc(a)}" class="value">-</div></div><div class="fact"><small>Map</small><div id="map-${esc(a)}" class="value">-</div></div><div class="fact"><small>HP / MP</small><div id="potions-${esc(a)}" class="value">-</div></div><div class="fact"><small>Auto</small><div id="auto-${esc(a)}" class="value">-</div></div><div class="fact"><small>Vị trí</small><div id="pos-${esc(a)}" class="value">-</div></div></div><div class="section"><h3>Auto Farm</h3><div class="actions"><button id="near-${esc(a)}" class="gold" disabled onclick="farm('${esc(a)}',1)">Gần nhất</button><button id="here-${esc(a)}" class="gold" disabled onclick="farm('${esc(a)}',2)">Tại chỗ</button></div><button id="off-${esc(a)}" onclick="farmOff('${esc(a)}')">Tắt Auto Farm</button></div><div class="section"><h3>HP / MP tự mua khi túi và kho hết</h3><div class="checkrow"><label><input id="hp-on-${esc(a)}" type="checkbox"> Tự mua HP</label><input id="hp-amount-${esc(a)}" type="number" min="1" max="60" value="60" aria-label="Số lượng HP"></div><div class="checkrow"><label><input id="mp-on-${esc(a)}" type="checkbox"> Tự mua MP</label><input id="mp-amount-${esc(a)}" type="number" min="1" max="60" value="60" aria-label="Số lượng MP"></div><div class="dose"><select id="hp-size-${esc(a)}"><option value="0">HP nhỏ</option><option value="1">HP vừa</option><option value="2">HP lớn</option></select><select id="mp-size-${esc(a)}"><option value="0">MP nhỏ</option><option value="1">MP vừa</option><option value="2">MP lớn</option></select></div><button class="gold" onclick="saveRefill('${esc(a)}')">Lưu hồi bình</button></div><div class="section"><h3>Mua thủ công</h3><div class="travel"><input id="buy-${esc(a)}" type="number" min="1" max="60" value="60" placeholder="Số lượng"><button onclick="buy('${esc(a)}','hp')">Mua HP</button><button onclick="buy('${esc(a)}','mp')">Mua MP</button></div></div><div class="section"><h3>Di chuyển</h3><div class="travel"><select id="travel-${esc(a)}">${MAPS.map((m,i)=>`<option value="${i}">${i+1}. ${m}</option>`).join('')}</select><button onclick="goMap('${esc(a)}')">Đi tới</button></div></div><p id="status-${esc(a)}" class="status"></p></article>`}
function draw(x){let a=x.alias,b=$('badge-'+a);if(!b)return;b.textContent=x.online?'Đang online':'Ngoại tuyến';b.className='badge '+(x.online?'online':'');$('character-'+a).textContent=x.character||'-';$('coins-'+a).textContent=Number(x.coins||0).toLocaleString('vi-VN');$('level-'+a).textContent=x.level??'-';$('realm-'+a).textContent=x.realm||'-';$('map-'+a).textContent=x.map||'-';$('potions-'+a).textContent=Number(x.hp_potions||0)+' / '+Number(x.mp_potions||0);$('auto-'+a).textContent=x.auto?'Đang bật · '+(x.farm_mode===2?'Tại chỗ':'Gần nhất'):'Đang tắt';$('pos-'+a).textContent=x.position?x.position.x+' · '+x.position.y:'-';$('status-'+a).textContent=x.stock_status||x.travel_status||x.status||'';$('near-'+a).disabled=!x.online;$('here-'+a).disabled=!x.online;$('off-'+a).disabled=!x.online||!x.auto;if(x.map){let i=MAPS.indexOf(x.map);if(i>=0)$('travel-'+a).value=i}}
async function poll(a){try{draw(await api('/api/state/'+encodeURIComponent(a)))}catch(e){let s=$('status-'+a);if(s)s.textContent=e.message}}async function login(a,p,save){try{await api('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({alias:a,password:p,save})});$('notice').textContent='Đã mở kết nối cho '+a;refresh()}catch(e){$('notice').textContent=e.message;$('notice').className='status error'}}$('form').onsubmit=e=>{e.preventDefault();login($('alias').value.trim(),$('password').value,$('save').checked)};window.farm=async(a,m)=>{try{await api('/api/farm/'+encodeURIComponent(a)+'/'+m,{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.farmOff=async a=>{try{await api('/api/auto/'+encodeURIComponent(a)+'/false',{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.saveRefill=async a=>{try{await api('/api/refill/'+encodeURIComponent(a),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hp_size:+$('hp-size-'+a).value,mp_size:+$('mp-size-'+a).value,return_to_farm:true,hp_enabled:$('hp-on-'+a).checked,mp_enabled:$('mp-on-'+a).checked,hp_amount:+$('hp-amount-'+a).value,mp_amount:+$('mp-amount-'+a).value})});poll(a)}catch(e){alert(e.message)}};window.buy=async(a,k)=>{try{await api('/api/stock/'+encodeURIComponent(a),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:k,amount:Math.max(1,Math.min(60,+$('buy-'+a).value||1))})});poll(a)}catch(e){alert(e.message)}};window.removeAccount=async a=>{if(confirm('Xóa profile auto login và đóng kết nối?')){await api('/api/accounts/'+encodeURIComponent(a),{method:'DELETE'});refresh()}};window.goMap=async a=>{let i=$('travel-'+a).value;try{await api('/api/go/'+encodeURIComponent(a)+'/'+i,{method:'POST'});poll(a)}catch(e){alert(e.message)}};setInterval(()=>aliases.forEach(poll),2500);setInterval(()=>$('clock').textContent=new Date().toLocaleTimeString('vi-VN'),1000);refresh();</script></body></html>'''

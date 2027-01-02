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


def account_record(alias: str, password: str, refill: RefillIn | None = None) -> dict[str, Any]:
    record: dict[str, Any] = {"alias": alias, "password": password}
    if refill:
        record["refill"] = refill.model_dump()
    return record


def cultivation_percent(profile: dict[str, Any]) -> float | None:
    for key in ("tuvi", "tuVi", "cultivation", "cultivationPercent"):
        value = profile.get(key)
        if isinstance(value, (int, float)):
            return float(value * 100 if 0 <= value <= 1 else value)
    for current_key, maximum_key in (("exp", "expMax"), ("tuViExp", "tuViExpMax"), ("cultivationExp", "cultivationMax")):
        current, maximum = profile.get(current_key), profile.get(maximum_key)
        if isinstance(current, (int, float)) and isinstance(maximum, (int, float)) and maximum > 0:
            return current / maximum * 100
    return None


def normalize_purchase_amount(value: int) -> int:
    if not 1 <= value <= 120:
        raise ValueError("Số lượng phải từ 1 đến 120")
    return value


class AccountIn(BaseModel):
    alias: str
    password: str
    save: bool = True
    channel: int | None = None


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
    def __init__(self, alias: str, password: str, saved_refill: dict[str, Any] | None = None, preferred_channel: int | None = None):
        self.alias, self.password = alias, password
        self.ws = None
        self.stop = False
        self.online = False
        self.status = "Chưa kết nối"
        self.data: dict[str, Any] = {"alias": alias, "auto": False}
        self.refill: RefillIn | None = RefillIn(**saved_refill) if saved_refill else None
        self.farm_position: dict[str, int] | None = None
        self.returning = False
        self.auto_refill_task: asyncio.Task | None = None
        self.breakthrough_task: asyncio.Task | None = None
        self.breakthrough_action_task: asyncio.Task | None = None
        self.breakthrough_attempt_at = 0.0
        self.preferred_channel = preferred_channel if preferred_channel in (1, 2) else None
        if self.refill:
            self.data["refill"] = self.refill.model_dump()
            self.data["hp_size"] = self.refill.hp_size
            self.data["mp_size"] = self.refill.mp_size
        self.task = asyncio.create_task(self.run())

    async def connect(self):
        self.status = "Đang đăng nhập"
        login = await self.request_entry("login")
        token = login.get("token")
        if not token:
            raise RuntimeError(str(login.get("error", "Không nhận được token đăng nhập")))
        slot = login.get("active") or (login.get("slots") or [{}])[0].get("slot") or 1
        channel = self.preferred_channel or login.get("playing") or (login.get("slots") or [{}])[0].get("channel") or 1
        self.data["channel"] = channel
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
            self.breakthrough_task = asyncio.create_task(self.breakthrough_loop())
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
            self.data.update({"id": message.get("id"), "account": message.get("account")})
            if message.get("channel") is not None:
                self.data["channel"] = message["channel"]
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
            "hp_potions_all": [p.get("pills", 0), p.get("healM", 0), p.get("healL", 0)],
            "mp_potions_all": [p.get("tonics", 0), p.get("manaM", 0), p.get("manaL", 0)],
            "hp_vault_all": [p.get("work", {}).get("vault", {}).get(k, 0) for k in ("pills", "healM", "healL")],
            "mp_vault_all": [p.get("work", {}).get("vault", {}).get(k, 0) for k in ("tonics", "manaM", "manaL")],
            "tuvi_percent": cultivation_percent(p),
            "tuvi_remaining": None if cultivation_percent(p) is None else max(0, 100 - cultivation_percent(p)),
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
        if refill.hp_enabled and not 1 <= refill.hp_amount <= 120:
            raise RuntimeError("Số lượng HP phải từ 1 đến 120")
        if refill.mp_enabled and not 1 <= refill.mp_amount <= 120:
            raise RuntimeError("Số lượng MP phải từ 1 đến 120")
        self.refill = refill
        self.data["refill"] = refill.model_dump()
        self.data["hp_size"] = refill.hp_size
        self.data["mp_size"] = refill.mp_size

    def save_refill(self) -> None:
        accounts = load_accounts()
        for record in accounts:
            if record.get("alias") == self.alias:
                record["refill"] = self.refill.model_dump() if self.refill else None
                save_accounts(accounts)
                return

    async def buy_store_potions(self, request: StockIn) -> None:
        if request.kind not in ("hp", "mp"):
            raise RuntimeError("Loại bình không hợp lệ")
        try:
            normalize_purchase_amount(request.amount)
        except ValueError as exc:
            raise RuntimeError(str(exc))
        if not self.ws or not self.online:
            raise RuntimeError("Tài khoản chưa online")
        profile = self.data.get("profile", {})
        is_mp = request.kind == "mp"
        dose_index = int(profile.get("doses", [0, 0])[1 if is_mp else 0])
        medicine_index = dose_index * 2 + (1 if is_mp else 0)
        stock_key = ["pills", "tonics", "healM", "manaM", "healL", "manaL"][medicine_index]
        work_index = 5 + medicine_index
        price = [10, 35, 100][dose_index]

        remaining = request.amount
        while remaining:
            profile = self.data.get("profile", {})
            current = int(profile.get(stock_key, 0) or 0)
            if current:
                await self.ws.send(packet("work", cmd="store", i=work_index, value=current))
                await asyncio.sleep(0.7)
            profile = self.data.get("profile", {})
            coins = int(profile.get("coins", 0) or 0)
            count = min(60, remaining, coins // price)
            if count <= 0:
                raise RuntimeError("Không đủ linh thạch để mua")
            await self.ws.send(packet("buy", i=1 if is_mp else 0, cmd="remote", slot=dose_index, value=count * price))
            await asyncio.sleep(0.9)
            profile = self.data.get("profile", {})
            bought = int(profile.get(stock_key, 0) or 0)
            if bought:
                await self.ws.send(packet("work", cmd="store", i=work_index, value=bought))
                await asyncio.sleep(0.7)
            remaining -= count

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
                if self.breakthrough_task:
                    self.breakthrough_task.cancel()
                    self.breakthrough_task = None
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
        if not 1 <= amount <= 120 or not self.ws or not self.online:
            return
        profile = self.data.get("profile", {})
        is_mp = kind == "mp"
        dose_index = int(profile.get("doses", [0, 0])[1 if is_mp else 0])
        medicine_index = dose_index * 2 + (1 if is_mp else 0)
        stock_key = ["pills", "tonics", "healM", "manaM", "healL", "manaL"][medicine_index]
        work_index = 5 + medicine_index
        vault = int(profile.get("work", {}).get("vault", {}).get(stock_key, 0) or 0)
        current = int(profile.get(stock_key, 0) or 0)
        if current >= 60:
            return
        if vault and current < 60:
            take = min(60 - current, vault)
            await self.ws.send(packet("work", cmd="take", i=work_index, value=take))
            self.data["stock_status"] = f"Đã rút {take} bình {kind.upper()} từ kho, mục tiêu túi 60"
            return
        price = [10, 35, 100][dose_index]
        coins = int(profile.get("coins", 0) or 0)
        count = min(60, amount, coins // price)
        if count <= 0:
            return
        await self.ws.send(packet("buy", i=1 if is_mp else 0, cmd="remote", slot=dose_index, value=count * price))
        await asyncio.sleep(0.9)
        if amount > 60:
            profile = self.data.get("profile", {})
            bought = int(profile.get(stock_key, 0) or 0)
            if bought:
                await self.ws.send(packet("work", cmd="store", i=work_index, value=bought))
                await asyncio.sleep(0.7)
                profile = self.data.get("profile", {})
                coins = int(profile.get("coins", 0) or 0)
                second = min(60, amount - 60, coins // price)
                if second:
                    await self.ws.send(packet("buy", i=1 if is_mp else 0, cmd="remote", slot=dose_index, value=second * price))
        self.data["stock_status"] = f"Tự mua {count} bình {kind.upper()} khi túi và kho đã hết"

    def _schedule_breakthrough(self) -> None:
        profile = self.data.get("profile", {})
        percent = cultivation_percent(profile)
        level = profile.get("lv")
        if percent is None or percent < 100:
            return
        if self.breakthrough_action_task and not self.breakthrough_action_task.done():
            return
        now = time.monotonic()
        if now - self.breakthrough_attempt_at < 15:
            return
        self.breakthrough_attempt_at = now
        self.breakthrough_action_task = asyncio.create_task(self._breakthrough())

    async def _breakthrough(self) -> None:
        await asyncio.sleep(0.5)
        if self.ws and self.online:
            await self.ws.send(packet("advance"))
            self.data["travel_status"] = "Đã gửi yêu cầu thăng bậc"

    async def breakthrough_loop(self):
        while self.online and not self.stop:
            try:
                self._schedule_breakthrough()
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                return

    async def close(self):
        self.stop = True
        if self.ws:
            await self.ws.close()
        self.task.cancel()

    async def switch_channel(self, channel: int) -> None:
        if channel not in (1, 2):
            raise RuntimeError("Kênh chỉ có 1 hoặc 2")
        self.preferred_channel = channel
        self.stop = True
        if self.ws:
            await self.ws.close()
        if not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.stop = False
        self.online = False
        self.status = f"Đang chuyển sang kênh {channel}"
        self.task = asyncio.create_task(self.run())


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
        connections[saved["alias"]] = Connection(saved["alias"], saved["password"], saved.get("refill"), saved.get("channel"))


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
    previous = next((x for x in load_accounts() if x.get("alias") == body.alias), None)
    record = account_record(body.alias, body.password, RefillIn(**previous["refill"]) if previous and previous.get("refill") else None)
    if body.save:
        accounts = [x for x in load_accounts() if x["alias"] != body.alias]
        if body.channel in (1, 2):
            record["channel"] = body.channel
        elif previous and previous.get("channel") in (1, 2):
            record["channel"] = previous["channel"]
        accounts.append(record)
        save_accounts(accounts)
    connections[body.alias] = Connection(body.alias, body.password, record.get("refill"), record.get("channel"))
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
        conn.save_refill()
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


@app.post("/api/channel/{alias}/{channel}")
async def change_channel(alias: str, channel: int):
    if channel not in (1, 2):
        raise HTTPException(400, "Kênh chỉ có 1 hoặc 2")
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    records = load_accounts()
    for record in records:
        if record.get("alias") == alias:
            record["channel"] = channel
            save_accounts(records)
            break
    await conn.switch_channel(channel)
    return {"ok": True, "channel": channel}


@app.post("/api/off/{alias}")
async def off_account(alias: str):
    conn = connections.get(alias)
    if not conn:
        raise HTTPException(404, "Tài khoản chưa được mở")
    await conn.close()
    connections.pop(alias, None)
    return {"ok": True, "alias": alias}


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

# Final compact dashboard with a modal for refill settings.
INDEX_HTML = r'''<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VBVD Control</title><style>
:root{color-scheme:dark;--card:#102633;--line:#2b5263;--gold:#edc46c;--muted:#9bb5bf;--green:#70e3a0}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 10% 0,#1d4858,#08131b 55%);font:13px system-ui;color:#edf7f8}main{max-width:1180px;margin:auto;padding:18px 12px}.head{display:flex;justify-content:space-between;margin-bottom:12px}.head h1{margin:0;color:var(--gold);font-size:22px}.muted,small,label{color:var(--muted)}.layout{display:grid;grid-template-columns:235px 1fr;gap:12px}.card,.account{background:#102633ed;border:1px solid var(--line);border-radius:12px;padding:12px;box-shadow:0 10px 28px #0005}h2,h3{margin:0 0 9px}.saved{display:grid;gap:5px;margin-bottom:10px}.saved button{text-align:left}input,select,button{width:100%;border:1px solid var(--line);border-radius:7px;background:#091923;color:#eef;padding:7px;font:inherit}button{cursor:pointer;background:#194456}button:hover{filter:brightness(1.15)}button.gold{background:#896225;border-color:#dfb653;font-weight:700}.accountgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:10px}.account header{display:flex;justify-content:space-between;align-items:start}.account h2{font-size:17px;color:var(--gold)}.badge{padding:3px 6px;border-radius:99px;background:#293742;color:var(--muted);font-size:11px}.badge.online{background:#164c38;color:var(--green)}.mini{display:grid;grid-template-columns:repeat(4,1fr);gap:5px;margin:9px 0}.fact{border:1px solid #244858;border-radius:7px;padding:6px;background:#0b1d28}.fact small{display:block;font-size:10px}.value{color:#f8d987;font-weight:700;overflow-wrap:anywhere}.section{border-top:1px solid #244858;margin-top:9px;padding-top:9px}.section h3{font-size:12px;color:var(--gold)}.actions,.travel{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:6px}.travel{grid-template-columns:1fr auto}.travel button{width:auto}.potions{width:100%;border-collapse:collapse;font-size:11px;margin:5px 0}.potions td,.potions th{padding:3px;text-align:center;border-bottom:1px solid #244858}.potions th:first-child,.potions td:first-child{text-align:left;color:var(--muted)}.icon{width:auto;background:#512e38}.status{min-height:17px;color:var(--muted);font-size:11px}.modal{display:none;position:fixed;inset:0;background:#0009;align-items:center;justify-content:center;padding:15px}.modal.open{display:flex}.modalbox{width:min(420px,100%);background:#102633;border:1px solid var(--line);border-radius:12px;padding:15px}.modalhead{display:flex;justify-content:space-between}.modalhead button{width:auto}.row{display:grid;grid-template-columns:1fr 85px;gap:7px;align-items:center;margin:8px 0}.row input[type=checkbox]{width:auto} @media(max-width:700px){.layout{grid-template-columns:1fr}.mini{grid-template-columns:repeat(2,1fr)}}
</style></head><body><main><header class="head"><div><h1>Vạn Binh Vấn Đạo</h1><span class="muted">VBVD · <span id="clock"></span></span></div></header><div class="layout"><aside class="card"><h2>Mở tài khoản</h2><div id="saved" class="saved"></div><form id="form"><label>Tài khoản</label><input id="alias" required autocomplete="username"><label>Mật khẩu</label><input id="password" type="password" required autocomplete="current-password"><label><input id="save" type="checkbox" checked style="width:auto"> Lưu profile mã hóa</label><button class="gold" type="submit">Đăng nhập</button></form><p id="notice" class="status"></p></aside><section id="accounts" class="accountgrid"><div class="card">Chưa có tài khoản.</div></section></div></main><div id="modal" class="modal"><div class="modalbox"><div class="modalhead"><h2>Setting HP / MP</h2><button onclick="closeModal()">X</button></div><p class="muted">Khi túi hết, bot rút từ kho tối đa 60 trước. Chỉ mua khi túi và kho cùng hết.</p><div class="row"><label><input id="set-hp-on" type="checkbox"> Tự động HP</label><input id="set-hp-amount" type="number" min="1" max="60" value="60"></div><div class="row"><label><input id="set-mp-on" type="checkbox"> Tự động MP</label><input id="set-mp-amount" type="number" min="1" max="60" value="60"></div><div class="row"><select id="set-hp-size"><option value="0">HP nhỏ</option><option value="1">HP vừa</option><option value="2">HP lớn</option></select><select id="set-mp-size"><option value="0">MP nhỏ</option><option value="1">MP vừa</option><option value="2">MP lớn</option></select></div><button class="gold" onclick="saveRefill()">Lưu setting</button><p id="modal-status" class="status"></p></div></div><script>
const MAPS=['Thê Hà','Nguyên Thính Tùng','Khe Lạc Anh','Thung lũng Đoạn Bia','Bến Hồng Liên','Núi Long Miên','Đồi Trà Vụ','Đầm Nạp Y','Hang Hồi Thanh','Trấn Chiếu Xuyên','Mỏ Phong Sa','Hẻm Nghịch Lưu','Thành Hà Lĩnh','Hang Phục Long','Hang Trầm Mặc','Hang Ngẫu Tâm','Hang Bách Mật','Vực Vạn Đăng','Đảo Lơ Lửng','Vườn Giới Tử','Lò Gốm Tỉnh Từ'];let aliases=[],selected='';const $=id=>document.getElementById(id);const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function api(u,o){let r=await fetch(u,o),x=await r.json();if(!r.ok)throw Error(x.detail||'Máy chủ báo lỗi');return x}
async function refresh(){let xs=await api('/api/accounts');aliases=xs.map(x=>x.alias);$('saved').innerHTML=xs.length?'<h3>Profiles</h3>'+xs.map(x=>`<button onclick="useSaved('${esc(x.alias)}')">${esc(x.alias)} ${x.online?'· online':''}</button>`).join(''):'';$('accounts').innerHTML=xs.length?xs.map(card).join(''):'<div class="card">Chưa có tài khoản.</div>';xs.forEach(x=>poll(x.alias))}function card(x){let a=esc(x.alias);return `<article class="account"><header><h2>${a}</h2><div><span id="badge-${a}" class="badge">Chờ</span> <button class="icon" onclick="removeAccount('${a}')">X</button></div></header><div class="mini"><div class="fact"><small>Nhân vật</small><b id="char-${a}">-</b></div><div class="fact"><small>Tử vi</small><b id="tuvi-${a}">-</b></div><div class="fact"><small>Tu vi</small><b id="level-${a}">-</b></div><div class="fact"><small>Linh thạch</small><b id="coins-${a}">-</b></div><div class="fact"><small>Map</small><b id="map-${a}">-</b></div><div class="fact"><small>Auto</small><b id="auto-${a}">-</b></div></div><table class="potions"><tr><th></th><th>Nhỏ</th><th>Vừa</th><th>Lớn</th></tr><tr><td>Túi HP</td><td id="hp0-${a}">0</td><td id="hp1-${a}">0</td><td id="hp2-${a}">0</td></tr><tr><td>Túi MP</td><td id="mp0-${a}">0</td><td id="mp1-${a}">0</td><td id="mp2-${a}">0</td></tr><tr><td>Kho HP</td><td id="vhp0-${a}">0</td><td id="vhp1-${a}">0</td><td id="vhp2-${a}">0</td></tr><tr><td>Kho MP</td><td id="vmp0-${a}">0</td><td id="vmp1-${a}">0</td><td id="vmp2-${a}">0</td></tr></table><div class="section"><h3>Auto Farm</h3><div class="actions"><button id="near-${a}" class="gold" onclick="farm('${a}',1)">Gần nhất</button><button id="here-${a}" class="gold" onclick="farm('${a}',2)">Tại chỗ</button></div><button id="off-${a}" onclick="farmOff('${a}')">Tắt Auto</button></div><div class="section"><button class="gold" onclick="openModal('${a}')">Setting tự mua HP / MP</button></div><div class="section"><div class="travel"><select id="travel-${a}">${MAPS.map((m,i)=>`<option value="${i}">${i+1}. ${m}</option>`).join('')}</select><button onclick="goMap('${a}')">Đi tới</button></div></div><p id="status-${a}" class="status"></p></article>`}
function draw(x){let a=x.alias,b=$('badge-'+a);if(!b)return;b.textContent=x.online?'Online':'Offline';b.className='badge '+(x.online?'online':'');$('char-'+a).textContent=x.character||'-';$('tuvi-'+a).textContent=x.tuvi_percent==null?'-':Number(x.tuvi_percent).toFixed(2)+'%';$('level-'+a).textContent=x.realm||'-';$('coins-'+a).textContent=Number(x.coins||0).toLocaleString('vi-VN');$('map-'+a).textContent=x.map||'-';$('auto-'+a).textContent=x.auto?'Bật':'Tắt';[['hp',x.hp_potions_all],['mp',x.mp_potions_all],['vhp',x.hp_vault_all],['vmp',x.mp_vault_all]].forEach(([k,v])=>(v||[0,0,0]).forEach((n,i)=>$(''+k+i+'-'+a).textContent=n||0));$('status-'+a).textContent=x.stock_status||x.travel_status||x.status||'';$('near-'+a).disabled=!x.online;$('here-'+a).disabled=!x.online;$('off-'+a).disabled=!x.online||!x.auto;if(x.refill&&selected===a){$('set-hp-on').checked=x.refill.hp_enabled;$('set-mp-on').checked=x.refill.mp_enabled;$('set-hp-amount').value=x.refill.hp_amount||60;$('set-mp-amount').value=x.refill.mp_amount||60;$('set-hp-size').value=x.hp_size??0;$('set-mp-size').value=x.mp_size??0}}
async function poll(a){try{draw(await api('/api/state/'+encodeURIComponent(a)))}catch(e){let s=$('status-'+a);if(s)s.textContent=e.message}}async function login(a,p,save){try{await api('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({alias:a,password:p,save})});refresh()}catch(e){$('notice').textContent=e.message}}$('form').onsubmit=e=>{e.preventDefault();login($('alias').value.trim(),$('password').value,$('save').checked)};window.useSaved=async a=>{let p=prompt('Mật khẩu cho '+a);if(p)login(a,p,true)};window.farm=async(a,m)=>{try{await api('/api/farm/'+encodeURIComponent(a)+'/'+m,{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.farmOff=async a=>{try{await api('/api/auto/'+encodeURIComponent(a)+'/false',{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.openModal=a=>{selected=a;$('modal').classList.add('open');poll(a)};window.closeModal=()=>{selected='';$('modal').classList.remove('open')};window.saveRefill=async()=>{try{await api('/api/refill/'+encodeURIComponent(selected),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hp_size:+$('set-hp-size').value,mp_size:+$('set-mp-size').value,return_to_farm:true,hp_enabled:$('set-hp-on').checked,mp_enabled:$('set-mp-on').checked,hp_amount:+$('set-hp-amount').value,mp_amount:+$('set-mp-amount').value})});$('modal-status').textContent='Đã lưu setting';poll(selected)}catch(e){$('modal-status').textContent=e.message}};window.removeAccount=async a=>{if(confirm('Xóa profile?')){await api('/api/accounts/'+encodeURIComponent(a),{method:'DELETE'});refresh()}};window.goMap=async a=>{try{await api('/api/go/'+encodeURIComponent(a)+'/'+$('travel-'+a).value,{method:'POST'});poll(a)}catch(e){alert(e.message)}};setInterval(()=>aliases.forEach(poll),2500);setInterval(()=>$('clock').textContent=new Date().toLocaleTimeString('vi-VN'),1000);refresh();</script></body></html>'''

# Apply small active-dashboard compatibility additions without duplicating the long inline template.
INDEX_HTML = INDEX_HTML.replace('max="60" value="60"', 'max="120" value="60"')
INDEX_HTML = INDEX_HTML.replace('<div class="fact"><small>Tử vi</small><b id="tuvi-${a}">-</b></div>', '<div class="fact"><small>Còn đến bậc</small><b id="tuvi-${a}">-</b></div>')
INDEX_HTML = INDEX_HTML.replace('<div class="fact"><small>Tu vi</small><b id="level-${a}">-</b></div>', '<div class="fact"><small>Cấp hiện tại</small><b id="level-${a}">-</b></div>')
INDEX_HTML = INDEX_HTML.replace('<div class="fact"><small>Auto</small><b id="auto-${a}">-</b></div></div><table', '<div class="fact"><small>Auto</small><b id="auto-${a}">-</b></div><div class="fact"><small>Tọa độ</small><b id="pos-${a}">-</b></div><div class="fact"><small>Kênh</small><b id="channel-${a}">-</b></div></div><table')
INDEX_HTML = INDEX_HTML.replace('<div class="section"><button class="gold" onclick="openModal', '<div class="section"><div class="travel"><select id="channel-${a}"><option value="1">Kênh 1</option><option value="2">Kênh 2</option></select><button onclick="changeChannel(\'${a}\')">Đổi kênh</button></div></div><div class="section"><button class="gold" onclick="openModal')
INDEX_HTML = INDEX_HTML.replace("$('tuvi-'+a).textContent=x.tuvi_percent==null?'-':Number(x.tuvi_percent).toFixed(2)+'%'", "$('tuvi-'+a).textContent=x.tuvi_remaining==null?'-':Number(x.tuvi_remaining).toFixed(2)+'%'")
INDEX_HTML = INDEX_HTML.replace("$('level-'+a).textContent=x.realm||'-'", "$('level-'+a).textContent=x.level==null?'-':x.level")
INDEX_HTML = INDEX_HTML.replace("$('map-'+a).textContent=x.map||'-'", "$('map-'+a).textContent=(x.map||'-')+' · '+(x.position?x.position.x+','+x.position.y:'-');$('pos-'+a).textContent=x.position?x.position.x+','+x.position.y:'-';$('channel-'+a).textContent=x.channel||'-';$('channel-'+a).value=x.channel||1")
INDEX_HTML = INDEX_HTML.replace("window.goMap=async a=>", "window.changeChannel=async a=>{try{await api('/api/channel/'+encodeURIComponent(a)+'/'+$('channel-'+a).value,{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.goMap=async a=>")
INDEX_HTML = INDEX_HTML.replace("window.goMap=async a=>", "window.offAccount=async a=>{if(!confirm('Tắt kết nối tài khoản này?'))return;try{await api('/api/off/'+encodeURIComponent(a),{method:'POST'});refresh()}catch(e){alert(e.message)}};window.goMap=async a=>")
INDEX_HTML = INDEX_HTML.replace('<div class="section"><button class="gold" onclick="openModal', '<div class="section"><button class="danger" onclick="offAccount(\'${a}\')">Tắt tài khoản</button></div><div class="section"><button class="gold" onclick="openModal')
INDEX_HTML = INDEX_HTML.replace('.accountgrid{display:grid;', '.danger{background:#71383d;border-color:#a85d63}.account{padding:9px}.account .mini{margin:5px 0}.account .section{margin-top:6px;padding-top:6px}.accountgrid{display:grid;')

# Legacy compact dashboard kept for reference. The modal dashboard above is the active page.
LEGACY_HTML = r'''<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VBVD Control</title><style>
:root{color-scheme:dark;--bg:#08131b;--card:#102633;--line:#2b5263;--gold:#edc46c;--muted:#9bb5bf;--green:#70e3a0;--red:#ff9d9d}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 10% 0,#1d4858,#08131b 55%);font:15px system-ui;color:#edf7f8}main{max-width:1240px;margin:auto;padding:24px 16px}.head{display:flex;justify-content:space-between;margin-bottom:16px}.head h1{margin:0;color:var(--gold);font-size:27px}.muted,label,small{color:var(--muted)}.layout{display:grid;grid-template-columns:280px 1fr;gap:16px}.card,.account{background:#102633ed;border:1px solid var(--line);border-radius:16px;padding:16px;box-shadow:0 14px 38px #0005}h2,h3{margin:0 0 12px}.saved{display:grid;gap:7px;margin-bottom:14px}.saved button{text-align:left}input,select,button{width:100%;border:1px solid var(--line);border-radius:9px;background:#091923;color:#eef;padding:10px;font:inherit}button{cursor:pointer;background:#194456}button:hover{filter:brightness(1.15)}button.gold{background:#896225;border-color:#dfb653;font-weight:700}.accountgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(350px,1fr));gap:14px}.account header{display:flex;justify-content:space-between;align-items:start}.account header h2{color:var(--gold)}.badge{padding:5px 8px;border-radius:99px;background:#293742;color:var(--muted);font-size:12px}.badge.online{background:#164c38;color:var(--green)}.mini{display:grid;grid-template-columns:repeat(4,1fr);gap:7px;margin:12px 0}.fact{border:1px solid #244858;border-radius:9px;padding:8px;background:#0b1d28}.fact small{display:block;margin-bottom:3px}.value{color:#f8d987;font-weight:700;overflow-wrap:anywhere}.section{border-top:1px solid #244858;margin-top:14px;padding-top:12px}.section h3{font-size:14px;color:var(--gold)}.actions,.travel,.dose,.checkrow{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}.travel{grid-template-columns:1fr auto}.travel button{width:auto}.checkrow{align-items:center}.checkrow label{margin:0}.checkrow input{width:auto}.icon{width:auto;padding:6px 10px;background:#512e38;border-color:#91505b}.status{min-height:20px;color:var(--muted)}.error{color:var(--red)}@media(max-width:760px){.layout{grid-template-columns:1fr}.mini{grid-template-columns:repeat(2,1fr)}.accountgrid{grid-template-columns:1fr}}
</style></head><body><main><header class="head"><div><h1>Vạn Binh Vấn Đạo</h1><div class="muted">Bảng điều khiển gọn · <span id="clock"></span></div></div></header><div class="layout"><aside class="card"><h2>Mở tài khoản</h2><div id="saved" class="saved"></div><form id="form"><label>Tên tài khoản</label><input id="alias" required autocomplete="username" placeholder="Ví dụ: betrau2"><label>Mật khẩu</label><input id="password" type="password" required autocomplete="current-password"><label><input id="save" type="checkbox" checked style="width:auto"> Lưu profile mã hóa</label><button class="gold" type="submit">Đăng nhập và giữ online</button></form><p id="notice" class="status"></p></aside><section id="accounts" class="accountgrid"><div class="card">Chưa có tài khoản đang chạy.</div></section></div></main><script>
const MAPS=['Thê Hà','Nguyên Thính Tùng','Khe Lạc Anh','Thung lũng Đoạn Bia','Bến Hồng Liên','Núi Long Miên','Đồi Trà Vụ','Đầm Nạp Y','Hang Hồi Thanh','Trấn Chiếu Xuyên','Mỏ Phong Sa','Hẻm Nghịch Lưu','Thành Hà Lĩnh','Hang Phục Long','Hang Trầm Mặc','Hang Ngẫu Tâm','Hang Bách Mật','Vực Vạn Đăng','Đảo Lơ Lửng','Vườn Giới Tử','Lò Gốm Tỉnh Từ'];let aliases=[];const $=id=>document.getElementById(id);const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));async function api(u,o){let r=await fetch(u,o),x=await r.json();if(!r.ok)throw Error(x.detail||'Máy chủ báo lỗi');return x}
async function refresh(){let xs=await api('/api/accounts');aliases=xs.map(x=>x.alias);$('saved').innerHTML=xs.length?'<h3>Profiles</h3>'+xs.map(x=>`<button type="button" onclick="useSaved('${esc(x.alias)}')">${esc(x.alias)} ${x.online?'· online':''}</button>`).join(''):'';$('accounts').innerHTML=xs.length?xs.map(x=>card(x.alias)).join(''):'<div class="card">Chưa có tài khoản đang chạy.</div>';xs.forEach(x=>poll(x.alias))}
window.useSaved=async a=>{let p=prompt('Nhập mật khẩu cho '+a);if(p)login(a,p,true)};function card(a){return `<article class="account" id="card-${esc(a)}"><header><h2>${esc(a)}</h2><div><span id="badge-${esc(a)}" class="badge">Đang chờ</span> <button class="icon" title="Xóa profile" aria-label="Xóa profile" onclick="removeAccount('${esc(a)}')">X</button></div></header><div class="mini"><div class="fact"><small>Nhân vật</small><div id="character-${esc(a)}" class="value">-</div></div><div class="fact"><small>Linh thạch</small><div id="coins-${esc(a)}" class="value">-</div></div><div class="fact"><small>Cấp độ</small><div id="level-${esc(a)}" class="value">-</div></div><div class="fact"><small>Cảnh giới</small><div id="realm-${esc(a)}" class="value">-</div></div><div class="fact"><small>Map</small><div id="map-${esc(a)}" class="value">-</div></div><div class="fact"><small>HP / MP</small><div id="potions-${esc(a)}" class="value">-</div></div><div class="fact"><small>Auto</small><div id="auto-${esc(a)}" class="value">-</div></div><div class="fact"><small>Vị trí</small><div id="pos-${esc(a)}" class="value">-</div></div></div><div class="section"><h3>Auto Farm</h3><div class="actions"><button id="near-${esc(a)}" class="gold" disabled onclick="farm('${esc(a)}',1)">Gần nhất</button><button id="here-${esc(a)}" class="gold" disabled onclick="farm('${esc(a)}',2)">Tại chỗ</button></div><button id="off-${esc(a)}" onclick="farmOff('${esc(a)}')">Tắt Auto Farm</button></div><div class="section"><h3>HP / MP tự mua khi túi và kho hết</h3><div class="checkrow"><label><input id="hp-on-${esc(a)}" type="checkbox"> Tự mua HP</label><input id="hp-amount-${esc(a)}" type="number" min="1" max="60" value="60" aria-label="Số lượng HP"></div><div class="checkrow"><label><input id="mp-on-${esc(a)}" type="checkbox"> Tự mua MP</label><input id="mp-amount-${esc(a)}" type="number" min="1" max="60" value="60" aria-label="Số lượng MP"></div><div class="dose"><select id="hp-size-${esc(a)}"><option value="0">HP nhỏ</option><option value="1">HP vừa</option><option value="2">HP lớn</option></select><select id="mp-size-${esc(a)}"><option value="0">MP nhỏ</option><option value="1">MP vừa</option><option value="2">MP lớn</option></select></div><button class="gold" onclick="saveRefill('${esc(a)}')">Lưu hồi bình</button></div><div class="section"><h3>Mua thủ công</h3><div class="travel"><input id="buy-${esc(a)}" type="number" min="1" max="60" value="60" placeholder="Số lượng"><button onclick="buy('${esc(a)}','hp')">Mua HP</button><button onclick="buy('${esc(a)}','mp')">Mua MP</button></div></div><div class="section"><h3>Di chuyển</h3><div class="travel"><select id="travel-${esc(a)}">${MAPS.map((m,i)=>`<option value="${i}">${i+1}. ${m}</option>`).join('')}</select><button onclick="goMap('${esc(a)}')">Đi tới</button></div></div><p id="status-${esc(a)}" class="status"></p></article>`}
function draw(x){let a=x.alias,b=$('badge-'+a);if(!b)return;b.textContent=x.online?'Đang online':'Ngoại tuyến';b.className='badge '+(x.online?'online':'');$('character-'+a).textContent=x.character||'-';$('coins-'+a).textContent=Number(x.coins||0).toLocaleString('vi-VN');$('level-'+a).textContent=x.level??'-';$('realm-'+a).textContent=x.realm||'-';$('map-'+a).textContent=x.map||'-';$('potions-'+a).textContent=Number(x.hp_potions||0)+' / '+Number(x.mp_potions||0);$('auto-'+a).textContent=x.auto?'Đang bật · '+(x.farm_mode===2?'Tại chỗ':'Gần nhất'):'Đang tắt';$('pos-'+a).textContent=x.position?x.position.x+' · '+x.position.y:'-';$('status-'+a).textContent=x.stock_status||x.travel_status||x.status||'';$('near-'+a).disabled=!x.online;$('here-'+a).disabled=!x.online;$('off-'+a).disabled=!x.online||!x.auto;if(x.map){let i=MAPS.indexOf(x.map);if(i>=0)$('travel-'+a).value=i}}
async function poll(a){try{draw(await api('/api/state/'+encodeURIComponent(a)))}catch(e){let s=$('status-'+a);if(s)s.textContent=e.message}}async function login(a,p,save){try{await api('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({alias:a,password:p,save})});$('notice').textContent='Đã mở kết nối cho '+a;refresh()}catch(e){$('notice').textContent=e.message;$('notice').className='status error'}}$('form').onsubmit=e=>{e.preventDefault();login($('alias').value.trim(),$('password').value,$('save').checked)};window.farm=async(a,m)=>{try{await api('/api/farm/'+encodeURIComponent(a)+'/'+m,{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.farmOff=async a=>{try{await api('/api/auto/'+encodeURIComponent(a)+'/false',{method:'POST'});poll(a)}catch(e){alert(e.message)}};window.saveRefill=async a=>{try{await api('/api/refill/'+encodeURIComponent(a),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({hp_size:+$('hp-size-'+a).value,mp_size:+$('mp-size-'+a).value,return_to_farm:true,hp_enabled:$('hp-on-'+a).checked,mp_enabled:$('mp-on-'+a).checked,hp_amount:+$('hp-amount-'+a).value,mp_amount:+$('mp-amount-'+a).value})});poll(a)}catch(e){alert(e.message)}};window.buy=async(a,k)=>{try{await api('/api/stock/'+encodeURIComponent(a),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:k,amount:Math.max(1,Math.min(60,+$('buy-'+a).value||1))})});poll(a)}catch(e){alert(e.message)}};window.removeAccount=async a=>{if(confirm('Xóa profile auto login và đóng kết nối?')){await api('/api/accounts/'+encodeURIComponent(a),{method:'DELETE'});refresh()}};window.goMap=async a=>{let i=$('travel-'+a).value;try{await api('/api/go/'+encodeURIComponent(a)+'/'+i,{method:'POST'});poll(a)}catch(e){alert(e.message)}};setInterval(()=>aliases.forEach(poll),2500);setInterval(()=>$('clock').textContent=new Date().toLocaleTimeString('vi-VN'),1000);refresh();</script></body></html>'''

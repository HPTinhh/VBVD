"""Keep one Van Binh Van Dao account connected.

This client only performs the site's login/resume handshake and health pings.
It does not send gameplay, combat, chat, or purchase actions.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import secrets
import signal
import sys
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection


WS_URL = "wss://play.vanbinhvandao.com/"
ORIGIN = "https://play.vanbinhvandao.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
PING_INTERVAL = 45
RECONNECT_MIN = 3
RECONNECT_MAX = 60


class SessionRejected(Exception):
    """The server rejected the current login token."""


def packet(action: str, **data: Any) -> str:
    return json.dumps({"action": action, "op": secrets.token_hex(16), **data})


async def receive_until(
    ws: ClientConnection, *, timeout: float = 15
) -> dict[str, Any]:
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout)
    except (asyncio.TimeoutError, websockets.ConnectionClosed) as exc:
        raise ConnectionError("server did not answer") from exc

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        message = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConnectionError("server sent invalid JSON") from exc
    if not isinstance(message, dict):
        raise ConnectionError("server sent an unexpected response")
    return message


async def login(alias: str, password: str) -> str:
    logging.info("connecting to the login service")
    async with websockets.connect(
        WS_URL,
        origin=ORIGIN,
        additional_headers={"User-Agent": USER_AGENT},
        open_timeout=15,
        close_timeout=5,
    ) as ws:
        await ws.send(packet("entry", cmd="login", alias=alias, password=password))
        reply = await receive_until(ws)
        if reply.get("error"):
            raise SessionRejected(str(reply["error"]))
        token = reply.get("token")
        if not isinstance(token, str) or not token:
            raise SessionRejected("login succeeded without a session token")
        logging.info("login accepted for account #%s", reply.get("account", "?"))
        return token


async def keep_world_connection(token: str, stop: asyncio.Event) -> None:
    async with websockets.connect(
        WS_URL,
        origin=ORIGIN,
        additional_headers={"User-Agent": USER_AGENT},
        open_timeout=15,
        close_timeout=5,
    ) as ws:
        await ws.send(
            packet(
                "hello",
                token=token,
                artsVersion=4,
                battleVersion=1,
                takeover=True,
            )
        )

        first = await receive_until(ws)
        if first.get("error"):
            raise SessionRejected(str(first["error"]))
        if not first.get("id"):
            raise ConnectionError("world connection was not accepted")
        logging.info(
            "online as %s on channel %s",
            first.get("alias") or first.get("account") or "account",
            first.get("channel", "?"),
        )

        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=PING_INTERVAL)
                continue
            except asyncio.TimeoutError:
                pass

            await ws.send(packet("ping", i=int(asyncio.get_running_loop().time() * 1000)))
            reply = await receive_until(ws, timeout=15)
            if reply.get("error"):
                raise SessionRejected(str(reply["error"]))
            if reply.get("pong") is not None:
                logging.info("still online")


async def run(alias: str, password: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    for name in ("SIGINT", "SIGTERM"):
        signal_name = getattr(signal, name, None)
        if signal_name is not None:
            try:
                loop.add_signal_handler(signal_name, stop.set)
            except (NotImplementedError, RuntimeError):
                pass

    delay = RECONNECT_MIN
    token: str | None = None
    while not stop.is_set():
        try:
            token = await login(alias, password)
            delay = RECONNECT_MIN
            await keep_world_connection(token, stop)
        except SessionRejected as exc:
            if "在線" in str(exc) or "online" in str(exc).lower():
                logging.error(
                    "account is already online elsewhere; close the old game "
                    "tab/session, then start this script again"
                )
                return
            logging.warning("session rejected: %s; logging in again", exc)
            token = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)
        except (OSError, ConnectionError, websockets.WebSocketException) as exc:
            logging.warning("connection lost: %s; retrying in %ss", exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)
        except asyncio.CancelledError:
            raise

    logging.info("stopped")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Keep the game account online")
    parser.add_argument("--alias", default=os.getenv("VBVD_ALIAS"))
    parser.add_argument("--password", default=os.getenv("VBVD_PASSWORD"))
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    alias = args.alias or input("Account: ").strip()
    password = args.password or getpass.getpass("Password: ")
    if not alias or not password:
        print("Account and password are required.", file=sys.stderr)
        return 2
    try:
        asyncio.run(run(alias, password))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

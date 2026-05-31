import asyncio
import json
import os
import time
from typing import Dict, Any

import websockets
from websockets.server import WebSocketServerProtocol

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
MAX_MB = int(os.getenv("MAX_MB", "50"))

clients: Dict[WebSocketServerProtocol, Dict[str, Any]] = {}


def public_user_packet(meta: Dict[str, Any], packet_type: str = "user_online") -> Dict[str, Any]:
    return {
        "type": packet_type,
        "client_id": meta.get("client_id"),
        "nickname": meta.get("nickname", "Unknown"),
        "sender_ip": meta.get("sender_ip", "server"),
        "time": time.time(),
    }


async def safe_send(ws: WebSocketServerProtocol, packet: Dict[str, Any]) -> None:
    try:
        await ws.send(json.dumps(packet, ensure_ascii=False))
    except Exception:
        pass


async def broadcast(packet: Dict[str, Any], exclude: WebSocketServerProtocol | None = None) -> None:
    dead = []
    for ws in list(clients.keys()):
        if ws is exclude:
            continue
        try:
            await ws.send(json.dumps(packet, ensure_ascii=False))
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.pop(ws, None)


async def handler(ws: WebSocketServerProtocol):
    remote_ip = "server"
    try:
        if ws.remote_address:
            remote_ip = str(ws.remote_address[0])
    except Exception:
        pass

    clients[ws] = {"client_id": None, "nickname": "Unknown", "sender_ip": remote_ip}

    try:
        async for raw in ws:
            try:
                packet = json.loads(raw)
            except Exception:
                continue

            packet_type = packet.get("type")
            client_id = packet.get("client_id")
            nickname = packet.get("nickname", "Unknown")

            if client_id:
                old_id = clients[ws].get("client_id")
                clients[ws].update({"client_id": client_id, "nickname": nickname, "sender_ip": remote_ip})

                if packet_type == "hello" and old_id != client_id:
                    for other_ws, meta in list(clients.items()):
                        if other_ws is not ws and meta.get("client_id"):
                            await safe_send(ws, public_user_packet(meta, "hello_back"))
                    await broadcast(public_user_packet(clients[ws], "user_online"), exclude=ws)
                    continue

            packet["sender_ip"] = remote_ip

            if packet_type == "goodbye":
                await broadcast(public_user_packet(clients[ws], "user_offline"), exclude=ws)
                continue

            await broadcast(packet, exclude=ws)

    finally:
        meta = clients.pop(ws, None)
        if meta and meta.get("client_id"):
            await broadcast(public_user_packet(meta, "user_offline"), exclude=ws)


async def main() -> None:
    print(f"Online Chat server listening on ws://{HOST}:{PORT}")
    async with websockets.serve(handler, HOST, PORT, max_size=MAX_MB * 1024 * 1024 * 2, ping_interval=20, ping_timeout=20):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())

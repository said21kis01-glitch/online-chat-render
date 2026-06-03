import json
import time
from typing import Dict, Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse

MAX_CLIENTS = 500
clients: Dict[WebSocket, Dict[str, Any]] = {}

app = FastAPI(title="Reley Relay Server")


def public_user_packet(meta: Dict[str, Any], packet_type: str = "user_online") -> Dict[str, Any]:
    return {
        "type": packet_type,
        "client_id": meta.get("client_id"),
        "nickname": meta.get("nickname", "Unknown"),
        "sender_ip": meta.get("sender_ip", "server"),
        "time": time.time(),
    }


@app.get("/")
async def root():
    return JSONResponse({
        "status": "ok",
        "service": "Reley WebSocket relay",
        "clients": len(clients),
    })


@app.head("/")
async def root_head():
    return PlainTextResponse("", status_code=200)


@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ok",
        "clients": len(clients),
        "time": time.time(),
    })


@app.head("/health")
async def health_head():
    return PlainTextResponse("", status_code=200)


@app.get("/ping")
async def ping():
    return PlainTextResponse("OK")


async def safe_send(ws: WebSocket, packet: Dict[str, Any]) -> None:
    try:
        await ws.send_text(json.dumps(packet, ensure_ascii=False))
    except Exception:
        clients.pop(ws, None)


async def broadcast(packet: Dict[str, Any], exclude: WebSocket | None = None) -> None:
    dead = []
    text = json.dumps(packet, ensure_ascii=False)

    for ws in list(clients.keys()):
        if ws is exclude:
            continue
        try:
            await ws.send_text(text)
        except Exception:
            dead.append(ws)

    for ws in dead:
        clients.pop(ws, None)


@app.websocket("/")
async def websocket_handler(ws: WebSocket):
    await ws.accept()

    if len(clients) >= MAX_CLIENTS:
        await ws.close(code=1013)
        return

    remote_ip = "server"
    try:
        if ws.client:
            remote_ip = str(ws.client.host)
    except Exception:
        pass

    clients[ws] = {
        "client_id": None,
        "nickname": "Unknown",
        "sender_ip": remote_ip,
    }

    try:
        while True:
            raw = await ws.receive_text()

            try:
                packet = json.loads(raw)
            except Exception:
                continue

            packet_type = packet.get("type")
            client_id = packet.get("client_id")
            nickname = packet.get("nickname", "Unknown")

            if client_id:
                old_id = clients[ws].get("client_id")
                clients[ws].update({
                    "client_id": client_id,
                    "nickname": nickname,
                    "sender_ip": remote_ip,
                })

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

    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        meta = clients.pop(ws, None)
        if meta and meta.get("client_id"):
            await broadcast(public_user_packet(meta, "user_offline"), exclude=ws)

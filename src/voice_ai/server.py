"""FastAPI bridge between one WebSocket client and one Gemini Live interaction."""

import asyncio
import logging
from contextlib import suppress
from functools import partial

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, WebSocketException

from .live import OUTPUT_RATE, SAMPLE_RATE, Events, SendAudio, run_live

app = FastAPI(title="Voice AI")
logger = logging.getLogger(__name__)
MAX_CHUNK_BYTES = SAMPLE_RATE * 2  # Up to one second of mono int16 PCM.


async def forward_microphone(ws: WebSocket, send_audio: SendAudio) -> None:
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message["code"])
        chunk = message.get("bytes")
        if chunk is None:
            raise WebSocketException(1003, "Expected binary PCM audio.")
        if len(chunk) > MAX_CHUNK_BYTES:
            raise WebSocketException(
                1009, "Send at most one second per frame.")
        if not chunk or len(chunk) % 2:
            raise WebSocketException(
                1007, "Expected whole 16-bit PCM samples.")
        await send_audio(chunk)


async def forward_replies(ws: WebSocket, events: Events) -> bool:
    async for event in events:
        if isinstance(event, bytes):
            await ws.send_bytes(event)
        else:
            await ws.send_json(event)
            if event["event_type"] == "reconnecting":
                return True
    return False


async def relay(ws: WebSocket, send_audio: SendAudio, events: Events) -> bool:
    await ws.send_json({
        "event_type": "ready",
        "input_rate": SAMPLE_RATE,
        "output_rate": OUTPUT_RATE,
    })
    microphone = asyncio.create_task(forward_microphone(ws, send_audio))
    replies = asyncio.create_task(forward_replies(ws, events))
    try:
        done, _ = await asyncio.wait(
            (microphone, replies), return_when=asyncio.FIRST_COMPLETED
        )
        if microphone in done:
            microphone.result()  # Propagate disconnects and invalid frames.
        return replies.result()
    finally:
        microphone.cancel()
        replies.cancel()
        await asyncio.gather(microphone, replies, return_exceptions=True)


@app.websocket("/ws")
async def voice(ws: WebSocket) -> None:
    origin = ws.headers.get("origin")
    scheme = "https" if ws.url.scheme == "wss" else "http"
    if origin and origin != f"{scheme}://{ws.url.netloc}":
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        await run_live(partial(relay, ws))
        await ws.close()
    except WebSocketDisconnect:
        return
    except WebSocketException:
        raise
    except Exception as exc:
        logger.error("Gemini Live session failed (%s)", type(exc).__name__)
        with suppress(WebSocketDisconnect):
            await ws.close(code=1011, reason="Gemini Live session failed.")


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=8000, ws_max_size=MAX_CHUNK_BYTES)

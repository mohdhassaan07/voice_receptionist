"""Gemini Live transport shared by the local microphone and FastAPI server."""

import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from functools import partial

from dotenv import load_dotenv
from google import genai

SAMPLE_RATE = 16_000
OUTPUT_RATE = 24_000
API_VERSION = "v1beta"

type SendAudio = Callable[[bytes], Awaitable[None]]
type Events = AsyncIterator[bytes | dict[str, str]]
type SessionHandler = Callable[[SendAudio, Events], Awaitable[bool]]


async def send_audio(session, chunk: bytes) -> None:
    await session.send({
        "event_type": "input.audio.append",
        "data": base64.b64encode(chunk).decode("ascii"),
    })


async def receive_events(session) -> Events:
    """Keep interaction IDs and continuation tokens on the server."""
    async for event in session.receive():
        kind = event.event_type
        if kind == "output.audio.append":
            if event.data:
                yield base64.b64decode(event.data)
        elif kind in (
            "output.transcript.start",
            "output.transcript.delta",
            "output.transcript.stop",
        ):
            yield event.model_dump(
                mode="json",
                include={"event_type", "transcript_id", "source", "text", "transcription_type"},
                exclude_none=True,
            )
        elif kind == "interaction.status_update":
            yield {"event_type": kind, "status": event.status}
        elif kind == "output.interrupted":
            yield {"event_type": kind}
        elif kind == "interaction.requires_reconnection":
            yield {"event_type": "reconnecting"}
            return
        elif kind in (
            "interaction.completed",
            "interaction.canceled",
            "interaction.cancelled",
        ):
            return
        elif kind == "error":
            raise RuntimeError("Gemini Live reported a session error.")


async def create_interaction(ai):
    return await ai.interactions.create(
        model="gemini-live-1",
        store=False,
        system_instruction="You are a helpful, concise voice assistant.",
        generation_config={
            "thinking_level": "low",
            "speech_config": [{"voice": "Achird", "language": "en-US"}],
            "audio_config": {
                "input_stream": f"audio/pcm;rate={SAMPLE_RATE}",
                "vad_mode": "auto",
            },
        },
        api_version=API_VERSION,
    )


async def run_live(handle_session: SessionHandler) -> None:
    """Create one interaction and resume it only on a Gemini reconnect request."""
    load_dotenv()
    with genai.Client(http_options={"api_version": API_VERSION}) as client:
        async with client.aio as ai:
            interaction = await create_interaction(ai)
            reconnect = True
            while reconnect:
                async with ai.interactions.connect(
                    interaction.id, api_version=API_VERSION
                ) as session:
                    reconnect = False
                    try:
                        reconnect = await handle_session(
                            partial(send_audio, session), receive_events(session)
                        )
                    finally:
                        # Exiting the SDK context alone only detaches the socket.
                        if not reconnect:
                            with suppress(Exception):
                                await session.cancel()

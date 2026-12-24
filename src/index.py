import argparse
import asyncio
import json
import queue
import wave

import sounddevice as sd
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from voice_ai.live import OUTPUT_RATE, SAMPLE_RATE, Events, SendAudio, run_live

CHUNK_FRAMES = SAMPLE_RATE // 10  # 100 ms of mono audio


async def stream_microphone(send_audio: SendAudio) -> None:
    loop = asyncio.get_running_loop()
    chunks = asyncio.Queue(maxsize=10)

    def enqueue(chunk: bytes) -> None:
        # Keep at most one second of audio if the connection falls behind.
        if chunks.full():
            chunks.get_nowait()
        chunks.put_nowait(chunk)

    def on_audio(indata, frames, time, status):
        # PortAudio reuses the input buffer on its own thread.
        loop.call_soon_threadsafe(enqueue, bytes(indata))

    with sd.RawInputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="int16",
        blocksize=CHUNK_FRAMES,
        callback=on_audio,
    ):
        print("Listening... Speak, then pause.")
        while True:
            await send_audio(await chunks.get())


def play_reply(chunks: queue.Queue[bytes]) -> None:
    # Speaker writes block, so run the entire stream on a worker thread.
    try:
        with sd.RawOutputStream(
            samplerate=OUTPUT_RATE, channels=1, dtype="int16"
        ) as speaker:
            while True:
                speaker.write(chunks.get())
    except queue.ShutDown:
        # Exiting the stream drains the last samples before closing it.
        pass
    except sd.PortAudioError as exc:
        print(f"Speaker unavailable ({exc}).")


def save_reply(audio: bytearray) -> None:
    with wave.open("output_24k.wav", "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(OUTPUT_RATE)
        wav.writeframes(audio)
    print("Saved latest reply to output_24k.wav")


async def converse(send_audio: SendAudio, events: Events) -> bool:
    """Handle multiple turns. Return True only if Gemini requests a reconnect."""
    transcripts: dict[str, tuple[str, list[str]]] = {}
    output_pcm = bytearray()
    playback = queue.Queue[bytes]()
    player = None
    reconnect = False

    async with asyncio.TaskGroup() as tasks:
        microphone = tasks.create_task(stream_microphone(send_audio))
        try:
            async for event in events:
                if isinstance(event, bytes):
                    if player is None:
                        # Keep Gemini's voice out of the microphone.
                        microphone.cancel()
                        player = tasks.create_task(
                            asyncio.to_thread(play_reply, playback))
                        print("Playing Gemini's reply...")
                    output_pcm.extend(event)
                    if not player.done():
                        playback.put_nowait(event)
                    continue

                etype = event["event_type"]
                transcript_id = event.get("transcript_id", "")
                if etype == "output.transcript.start":
                    transcripts[transcript_id] = (event.get("source") or "model", [])
                elif (
                    etype == "output.transcript.delta"
                    and event.get("transcription_type") != "interim"
                    and event.get("text")
                ):
                    if transcript_id in transcripts:
                        transcripts[transcript_id][1].append(event["text"])
                elif etype == "output.transcript.stop":
                    entry = transcripts.pop(transcript_id, None)
                    if entry:
                        print(f"[{entry[0]}] {''.join(entry[1])}")
                elif etype == "output.interrupted" or (
                    etype == "interaction.status_update" and event["status"] == "idle"
                ):
                    # One reply can contain multiple audio segments. Wait for idle.
                    if player is not None:
                        playback.shutdown(immediate=etype == "output.interrupted")
                        await player
                        # save_reply(output_pcm)
                        output_pcm.clear()
                        playback = queue.Queue[bytes]()
                        player = None
                        microphone = tasks.create_task(
                            stream_microphone(send_audio))
                elif etype in ("interaction.requires_reconnection", "reconnecting"):
                    print("Reconnecting to the same conversation...")
                    reconnect = True
                    break

            # The server can close the connection before sending an idle event.
            if player is not None:
                playback.shutdown()
                await player
                # save_reply(output_pcm)
        finally:
            microphone.cancel()
            playback.shutdown(immediate=True)
    return reconnect


async def websocket_events(ws) -> Events:
    async for message in ws:
        yield message if isinstance(message, bytes) else json.loads(message)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Talk to Gemini Live.")
    parser.add_argument(
        "--server", nargs="?", const="ws://127.0.0.1:8000/ws", metavar="URL",
        help="Use the FastAPI server (default URL ws://127.0.0.1:8000/ws).",
    )
    args = parser.parse_args()
    print("Press Ctrl+C to end the conversation.")
    if not args.server:
        await run_live(converse)
        return

    async with connect(args.server, compression=None) as ws:
        while True:
            ready = json.loads(await ws.recv())
            if ready["event_type"] != "ready":
                raise RuntimeError("Expected the voice server's ready event.")
            if not await converse(ws.send, websocket_events(ws)):
                break


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except* KeyboardInterrupt:
        print("\nStopped.")
    except* (ConnectionClosed, OSError) as errors:
        print(f"Voice server connection failed: {errors.exceptions[0]}")

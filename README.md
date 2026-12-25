# Voice AI

FastAPI connects each WebSocket client to a separate [Gemini Live 1 interaction](https://ai.google.dev/gemini-api/docs/live-api/live-interactions). The server holds the API key. The client handles microphone capture and speaker playback.

## Run locally

Use Python 3.14 and uv. Set `GEMINI_API_KEY` in the server's environment or in `voice_ai/.env`. Run both commands from the `voice_ai` directory.

Start the server in one terminal.

```powershell
uv run voice-ai
```

Start the microphone client in another terminal.

```powershell
uv run python src/index.py --server
```

Speak when the client prints `Listening...`, then pause. The microphone pauses during playback to prevent echo. Press Ctrl+C to disconnect. To connect directly to Gemini without the server, omit `--server`.

The server listens on loopback and has no user authentication. It accepts native clients and same-origin browser clients. Add authentication and TLS before exposing it to a network.

## WebSocket protocol

Connect to `ws://127.0.0.1:8000/ws`. Wait for a text frame like this before streaming.

```json
{"event_type":"ready","input_rate":16000,"output_rate":24000}
```

| Direction | Binary message format |
| --- | --- |
| Client to server | 16 kHz mono signed 16-bit little-endian PCM. Send 3,200 bytes every 100 ms, including silence for automatic speech detection. Maximum 32,000 bytes per message. |
| Server to client | 24 kHz mono signed 16-bit little-endian PCM. Queue each chunk for immediate playback. |

Audio messages contain raw samples without WAV headers. Read incoming messages while sending audio. The server also sends JSON text frames.

| `event_type` | Client behavior |
| --- | --- |
| `output.transcript.start` | Start a transcript using `transcript_id` and `source` (`user` or `model`). |
| `output.transcript.delta` | Append committed `text` for that ID. Treat `transcription_type: "interim"` as a replaceable preview. |
| `output.transcript.stop` | Finish the transcript for that ID. |
| `output.interrupted` | Discard queued playback. |
| `interaction.status_update` | When `status` is `idle`, let the last audio finish playing. Keep the socket open for the next turn. |
| `reconnecting` | Pause input until the next `ready`. The server resumes the same Gemini conversation. |

Close the socket to end the conversation. The server closes with code 1003 for text input, 1007 for empty or incomplete samples, 1009 for oversized messages, and 1011 for a Gemini session failure.

## Offline tests

```powershell
uv run python -m unittest discover -s tests -v
```

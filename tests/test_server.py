import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient
from google.genai import interactions

from voice_ai.database.appointments import CLINIC_TZ, Slot
from voice_ai.server import MAX_CHUNK_BYTES, app


class FakeSession:
    def __init__(self):
        self.events = asyncio.Queue()
        self.sent = []
        self.cancelled = Event()
        self.cancel = AsyncMock(side_effect=self.cancelled.set)

    async def send(self, event):
        self.sent.append(event)
        if isinstance(event, str) or event["event_type"] == "function_result":
            return
        self.events.put_nowait(interactions.OutputAudioStreamAppend(data=event["data"]))
        self.events.put_nowait(interactions.InteractionStatusUpdate(
            interaction_id="private", status="idle", continuation_token="secret"
        ))

    async def receive(self):
        while True:
            yield await asyncio.wait_for(self.events.get(), timeout=3)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.sessions = [FakeSession()]
        self.connections = []

        @asynccontextmanager
        async def connect(interaction_id, *, api_version):
            session = self.sessions[len(self.connections)]
            self.connections.append(interaction_id)
            yield session

        factory = self.enterContext(patch("voice_ai.live.genai.Client"))
        client = factory.return_value.__enter__.return_value
        ai = client.aio.__aenter__.return_value
        self.create = AsyncMock(return_value=SimpleNamespace(id="conversation"))
        ai.interactions.create = self.create
        ai.interactions.connect = connect

    def test_multiple_turns_and_disconnect(self):
        session = self.sessions[0]
        with self.client.websocket_connect("/ws", headers={"origin": "http://testserver"}) as ws:
            self.assertEqual(ws.receive_json(), {
                "event_type": "ready", "input_rate": 16000, "output_rate": 24000
            })
            for chunk in (b"\x01\x02", b"\x03\x04"):
                ws.send_bytes(chunk)
                self.assertEqual(ws.receive_bytes(), chunk)
                self.assertEqual(ws.receive_json(), {
                    "event_type": "interaction.status_update", "status": "idle"
                })
            # TestClient cancels the ASGI task on context exit. Wait for cleanup first.
            ws.close()
            self.assertTrue(session.cancelled.wait(2))
        self.assertIsInstance(session.sent[0], str)
        self.assertEqual(session.sent[1], {"event_type": "input.audio.append", "data": "AQI="})
        session.cancel.assert_awaited_once()

    def test_transcripts_and_interruption(self):
        events = self.sessions[0].events
        events.put_nowait(interactions.TranscriptEventStart(transcript_id="1", source="user"))
        events.put_nowait(interactions.TranscriptEventDelta(
            transcript_id="1", text="hello", transcription_type="final"
        ))
        events.put_nowait(interactions.TranscriptEventStop(transcript_id="1"))
        events.put_nowait(interactions.OutputInterruptedEvent())
        events.put_nowait(SimpleNamespace(event_type="interaction.completed"))
        with self.client.websocket_connect("/ws") as ws:
            ws.receive_json()
            self.assertEqual(ws.receive_json()["source"], "user")
            self.assertEqual(ws.receive_json()["text"], "hello")
            self.assertEqual(ws.receive_json()["event_type"], "output.transcript.stop")
            self.assertEqual(ws.receive_json(), {"event_type": "output.interrupted"})
            self.assertEqual(ws.receive()["code"], 1000)

    def test_reconnect_resumes_same_interaction(self):
        self.sessions[0].events.put_nowait(interactions.ReconnectionRequiredEvent())
        self.sessions.append(FakeSession())
        with self.client.websocket_connect("/ws") as ws:
            for kind in ("ready", "reconnecting", "ready"):
                self.assertEqual(ws.receive_json()["event_type"], kind)
            ws.send_bytes(bytes(3200))
            self.assertEqual(ws.receive_bytes(), bytes(3200))
            ws.close()
            self.assertTrue(self.sessions[1].cancelled.wait(2))
        self.assertEqual(self.connections, ["conversation", "conversation"])
        self.create.assert_awaited_once()
        self.sessions[0].cancel.assert_not_awaited()
        self.sessions[1].cancel.assert_awaited_once()

    def test_booking_requires_confirmation_and_returns_result_to_gemini(self):
        session = self.sessions[0]
        session.events.put_nowait(interactions.FunctionInvocation(
            name="book_appointment", call_id="call_1",
            arguments={"option_id": "slot_1", "patient_name": "Test",
                       "phone": "9000000001", "confirmed": False},
        ))
        session.events.put_nowait(SimpleNamespace(event_type="interaction.completed"))
        with self.client.websocket_connect("/ws") as ws:
            self.assertEqual(ws.receive_json()["event_type"], "ready")
            self.assertEqual(ws.receive()["code"], 1000)
        result = session.sent[1]
        self.assertEqual(result["call_id"], "call_1")
        self.assertEqual(result["result"], {"booked": False, "error": "confirmation_required"})

    def test_cancel_appointment_is_registered_and_returns_result_to_gemini(self):
        session = self.sessions[0]
        ref = "APT-012345ABCD"
        session.events.put_nowait(interactions.FunctionInvocation(
            name="cancel_appointment", call_id="cancel",
            arguments={"booking_ref": ref, "patient_name": "Test",
                       "phone": "9000000001", "confirmed": True},
        ))
        session.events.put_nowait(SimpleNamespace(event_type="interaction.completed"))
        expected = {"cancelled": True, "booking_ref": ref}
        with (
            patch("voice_ai.tools.cancel_appointment.cancel", return_value=expected) as cancel,
            self.client.websocket_connect("/ws") as ws,
        ):
            self.assertEqual(ws.receive_json()["event_type"], "ready")
            self.assertEqual(ws.receive()["code"], 1000)
        tools = self.create.call_args.kwargs["tools"]
        self.assertIn("cancel_appointment", [tool["name"] for tool in tools])
        cancel.assert_called_once_with(ref, "Test", "+919000000001")
        self.assertEqual(session.sent[1]["call_id"], "cancel")
        self.assertEqual(session.sent[1]["result"], expected)

    def test_offer_survives_reconnect_for_confirmed_booking(self):
        first, second = self.sessions[0], FakeSession()
        self.sessions.append(second)
        start = datetime(2030, 1, 7, 11, tzinfo=CLINIC_TZ)
        slot = Slot(1, "Test Dentist", 1, "Root Canal", start, start + timedelta(hours=1))
        first.events.put_nowait(interactions.FunctionInvocation(
            name="check_availability", call_id="check",
            arguments={"date": "2030-01-07", "time": "11:00", "service_type": "Root Canal"},
        ))
        first.events.put_nowait(interactions.ReconnectionRequiredEvent())
        second.events.put_nowait(interactions.FunctionInvocation(
            name="book_appointment", call_id="book",
            arguments={"option_id": "slot_1", "patient_name": "Test",
                       "phone": "9000000001", "confirmed": True},
        ))
        second.events.put_nowait(SimpleNamespace(event_type="interaction.completed"))
        with (
            patch("voice_ai.tools.book_appointment.lookup_slot", return_value=slot),
            patch("voice_ai.tools.book_appointment.reserve", return_value={"booked": True}) as reserve,
            self.client.websocket_connect("/ws") as ws,
        ):
            for kind in ("ready", "reconnecting", "ready"):
                self.assertEqual(ws.receive_json()["event_type"], kind)
            self.assertEqual(ws.receive()["code"], 1000)
        self.assertEqual(first.sent[1]["result"]["option_id"], "slot_1")
        reserve.assert_called_once()
        self.assertEqual(reserve.call_args.args[-1], slot)
        self.assertEqual(second.sent[0]["call_id"], "book")
        self.assertEqual(second.sent[0]["result"], {"booked": True})

    def test_invalid_audio(self):
        for data, code in (("text", 1003), (b"", 1007), (b"x", 1007),
                           (bytes(MAX_CHUNK_BYTES + 2), 1009)):
            with self.subTest(code=code), self.client.websocket_connect("/ws") as ws:
                ws.receive_json()
                if isinstance(data, str):
                    ws.send_text(data)
                else:
                    ws.send_bytes(data)
                self.assertEqual(ws.receive()["code"], code)
            self.sessions[-1].cancel.assert_awaited_once()
            self.sessions.append(FakeSession())

    def test_rejects_foreign_browser_before_creating_interaction(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws", headers={"origin": "https://other.test"}):
                self.fail("Unexpected connection")
        self.create.assert_not_awaited()

    def test_upstream_error_does_not_expose_private_details(self):
        self.create.side_effect = ValueError("sensitive details")
        with self.assertLogs("voice_ai.server"), self.client.websocket_connect("/ws") as ws:
            close = ws.receive()
            self.assertEqual(close["code"], 1011)
            self.assertNotIn("sensitive", close["reason"])

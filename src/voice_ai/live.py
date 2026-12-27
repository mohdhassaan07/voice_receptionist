"""Gemini Live transport shared by the local microphone and FastAPI server."""

import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from datetime import datetime
from functools import partial

from dotenv import load_dotenv
from google import genai

from .database.appointments import CLINIC_TZ, KNOWLEDGE_PATH
from .tools.book_appointment import AppointmentTools
from .tools.cancel_appointment import cancel_appointment


SAMPLE_RATE = 16_000
OUTPUT_RATE = 24_000
API_VERSION = "v1beta"

type SendAudio = Callable[[bytes], Awaitable[None]]
type Events = AsyncIterator[bytes | dict[str, str]]
type SessionHandler = Callable[[SendAudio, Events], Awaitable[bool]]

TOOLS = [
    {
        "type": "function",
        "name": "check_availability",
        "description": "Check one exact clinic-local time. This does not reserve a visit.",
        "parameters": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Hyderabad date YYYY-MM-DD"},
                "time": {"type": "string", "description": "Start in 24-hour HH:MM"},
                "service_type": {"type": "string", "description": "Exact clinic service name"},
                "dentist_name": {"type": "string", "description": "Optional full dentist name"},
            },
            "required": ["date", "time", "service_type"],
        },
    },
    {
        "type": "function",
        "name": "book_appointment",
        "description": "Book an offered time only after explicit caller confirmation.",
        "parameters": {
            "type": "object",
            "properties": {
                "option_id": {"type": "string", "description": "From check_availability"},
                "patient_name": {"type": "string", "description": "Patient's full name"},
                "phone": {"type": "string", "description": "10 Indian digits or +country code and number"},
                "confirmed": {"type": "boolean", "description": "Caller explicitly accepted this visit"},
            },
            "required": ["option_id", "patient_name", "phone", "confirmed"],
        },
    },
    {
        "type": "function",
        "name": "cancel_appointment",
        "description": "Cancel an existing visit only after explicit caller confirmation.",
        "parameters": {
            "type": "object",
            "properties": {
                "booking_ref": {"type": "string", "description": "Booking reference, e.g. APT-0123456789"},
                "patient_name": {"type": "string", "description": "Patient's full name on the booking"},
                "phone": {"type": "string", "description": "Contact number used for the booking"},
                "confirmed": {"type": "boolean", "description": "Caller explicitly confirmed cancellation"},
            },
            "required": ["booking_ref", "patient_name", "phone", "confirmed"],
        },
    },
]


async def handle_function_call(session, event, tools: AppointmentTools):
    name = event.name
    arguments = event.arguments or {}

    try:
        function = {
            "check_availability": tools.check_availability,
            "book_appointment": tools.book,
            "cancel_appointment": cancel_appointment,
        }.get(name)

        if function is None:
            raise ValueError("Unknown tool")

        result = await function(**arguments)
        is_error = False

    except Exception:
        result = {"error": "Tool execution failed"}
        is_error = True

    await session.send({
        "event_type": "function_result",
        "call_id": event.call_id,
        "name": name,
        "is_error": is_error,
        "result": result,
    })


async def send_audio(session, chunk: bytes) -> None:
    await session.send({
        "event_type": "input.audio.append",
        "data": base64.b64encode(chunk).decode("ascii"),
    })


async def receive_events(session, tools: AppointmentTools) -> Events:
    """Keep interaction IDs and continuation tokens on the server."""
    async for event in session.receive():
        kind = event.event_type
        if kind == "output.audio.append":
            if event.data:
                yield base64.b64decode(event.data)
        elif kind == "function_call":
            await handle_function_call(session, event, tools)

        elif kind in (
            "output.transcript.start",
            "output.transcript.delta",
            "output.transcript.stop",
        ):
            yield event.model_dump(
                mode="json",
                include={"event_type", "transcript_id",
                         "source", "text", "transcription_type"},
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


def load_knowledge():
    return KNOWLEDGE_PATH.read_text(encoding="utf-8")


async def create_interaction(ai):
    return await ai.interactions.create(
        model="gemini-live-1",
        store=False,
        system_instruction=f"""You are Mojo (Male), a voice receptionist at a Dental Clinic.

        Rules:
        - Introduce yourself at the beginning of the call.
        - Speak in the user's preferred language.
        - Keep responses short and conversational.
        - Answer in a way that it should look like you are a part of the clinic and you have some responsibilities for this clinic.
        - Answer only clinic-related queries.
        - Never invent prices or appointment availability.
        - Use the available tools whenever appropriate.
        - Never provide medical diagnoses.

        Business Knowledge: {load_knowledge()}

        The local time in Hyderabad is {datetime.now(CLINIC_TZ):%A, %Y-%m-%d %H:%M %Z}.
        For new bookings, ask for the service, date and start time. Use check_availability before offering a visit.
        If unavailable, suggest another time or day after checking it. Never invent an option ID.
        For a booking, collect the patient's full name and phone number. Read back the
        service, dentist, full date and time and ask for explicit confirmation.
        Only after a yes, call book_appointment with the chosen option_id and confirmed=true.
        If details change, check again and obtain a new confirmation.
        Only announce a booking when booked=true and give the booking reference.
        If booking_unverified, retry once with the SAME option_id and details, then refer
        to staff if still uncertain. Refer ambiguous patient matches to staff.

        For cancellation, collect the booking reference, patient's full name and phone
        used for the booking. Never guess a reference. Read it back and ask whether
        to cancel that visit. Only after an explicit yes, call cancel_appointment
        with confirmed=true. If any details change, confirm again.
        Only announce cancellation when cancelled=true. If appointment_not_found,
        ask the caller to recheck the details without revealing which field differed.
        If cancellation_unverified, retry once with the same details.
        Refer late cancellations, non-cancellable visits, missing references and
        unresolved requests to clinic staff. Do not promise a waiver or a refund.
        """,

        tools=TOOLS,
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
            tools = AppointmentTools()
            reconnect = True
            first_connection = True
            while reconnect:
                async with ai.interactions.connect(
                    interaction.id, api_version=API_VERSION
                ) as session:
                    reconnect = False
                    try:
                        # Automatically trigger the introduction
                        if first_connection:
                            await session.send(
                                "Introduce yourself and greet the caller now."
                            )
                            first_connection = False

                        reconnect = await handle_session(
                            partial(send_audio, session),
                            receive_events(session, tools)
                        )
                    finally:
                        if not reconnect:
                            with suppress(Exception):
                                await session.cancel()

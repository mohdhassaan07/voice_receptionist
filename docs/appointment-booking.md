# Appointment booking for Smile Dental Clinic

This design covers one Hyderabad clinic. Each visit uses one dentist for one
service. A dentist can see one patient at a time. If two dentists share a
single chair, model the chair as another bookable resource before accepting
parallel visits.

The [PostgreSQL schema](../src/voice_ai/database/appointment-schema.sql) seeds the three
services from [clinic.yaml](../src/voice_ai/knowledge/clinic.yaml). The optional
[development seed](../src/voice_ai/database/appointment-seed.sql) adds fictional
dentists and schedules. Use the clinic's actual roster before taking real calls.

The server reads `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` and `DB_PASSWORD`
from the environment or `.env`. Restart it after editing clinic hours or cancellation policy.

## What belongs in each table

```mermaid
erDiagram
    PATIENTS ||--o{ APPOINTMENTS : books
    DENTISTS ||--o{ DENTIST_SERVICES : offers
    SERVICES ||--o{ DENTIST_SERVICES : includes
    DENTIST_SERVICES ||--o{ APPOINTMENTS : permits
    DENTISTS ||--o{ DENTIST_HOURS : works
    DENTISTS o|--o{ SCHEDULE_BLOCKS : has
```

| Table | Purpose | Example |
| --- | --- | --- |
| `patients` | Name and normalized contact number | Two siblings can share a parent's number. |
| `dentists` | Each bookable clinician and their active flag | Mark an unavailable former employee inactive to keep history. |
| `services` | Service name, duration and active flag | Cleaning takes 30 minutes, root canal 60, implants 90. |
| `dentist_services` | Allowed dentist and service pairs | A cleaning appointment must reference an existing pair. |
| `dentist_hours` | Recurring local shifts by ISO weekday, Monday = 1 | Use 09:00–13:00 and 14:00–18:00 to leave a lunch break. |
| `schedule_blocks` | One-off leave, holidays or meetings | A null dentist ID blocks everyone. |
| `appointments` | Patient, dentist, service, actual interval, status and references | Store both ends so later duration changes preserve existing visits. |

The voice prompt uses the clinic YAML. Keep the service names there in sync
with PostgreSQL. Python reads opening hours from YAML and computes the end
time from the stored service duration.

## How Mojo handles a call

```mermaid
sequenceDiagram
    participant C as Caller
    participant M as Mojo
    participant B as Python booking service
    participant P as PostgreSQL
    C->>M: Can I get a cleaning Monday at 11 AM?
    M->>B: check_availability(date, time, service_type)
    B->>P: Read shifts, service duration, blocks and confirmed visits
    B-->>M: Return an available option with its ID
    M-->>C: Offer the time and ask for contact details
    C->>M: Give name and contact number
    M-->>C: Read back service, dentist, date and time. Shall I book it?
    C->>M: Yes
    M->>B: book_appointment(option_id, patient_name, phone, confirmed=true)
    B->>P: Recheck and save in one transaction
    alt Commit succeeds
        P-->>B: Confirmed appointment
        B-->>M: Return reference and saved details
        M-->>C: Confirm the time and give the reference
    else Time was taken
        B-->>M: Return slot_unavailable
        M-->>C: Ask for another time and check again
    end
```

### Find available times

Resolve relative dates in `Asia/Kolkata` and read back the full calendar date.
Store actual appointments and blocks as `timestamptz`. Calculate possible
starts on demand. There is no need to fill a table with empty time slots.

1. Find active dentists offering the requested active service. Intersect their
   shifts with the clinic's Monday–Saturday 09:00–20:00 hours. Sunday is closed.
2. Check one requested start time in 24-hour `HH:MM` format on a `YYYY-MM-DD`
   date. Reject past times. Require the entire visit to fit within one shift
   and finish by closing time. Optionally filter by exact `dentist_name`.
3. Skip any candidate overlapping a clinic block, that dentist's block or
   their confirmed visits. Two intervals overlap when
   `existing_start < candidate_end AND existing_end > candidate_start`.
4. Return the first available dentist. Keep the option's ID, dentist, service, duration
   and start in server-side interaction state. An offer reserves nothing.

For example, suppose a dentist works 09:00–13:00 with a root canal booked
10:00–11:00. A cleaning fits at 09:30 or 11:00. A 90-minute implant visit
cannot start at 09:30 because it would run until 11:00. It fits at 11:00.
At the clinic's 20:00 closing time, the latest possible implant start is 18:30.

### Save a confirmed choice

Keep database transactions short. Never hold a lock while waiting for speech.

1. Require explicit confirmation of the selected option. Generate one server-side
   UUID per booking intent. Reuse it across retries and reconnects. Keep it
   separate from the human-friendly booking reference and Gemini's tool call ID.
2. Start a transaction. Look up the request UUID first. For an identical retry,
   return the existing confirmed booking. Reject mismatched reuse or a changed status.
3. Lock the dentist row with `SELECT ... FOR UPDATE`. Recheck the service,
   duration, hours, blocks and appointment conflicts. If details changed,
   ask for a fresh choice. Schedule edits must use the same locking convention.
   For a clinic closure, lock all affected dentists in ID order and flag
   existing bookings for staff review before accepting the closure.
4. Normalize the phone number, assuming +91 for ten local digits. Match on
   both phone and case-insensitive full name, or create a new patient. Refer
   multiple matches to staff. This lookup does not verify caller identity.
5. Insert the confirmed appointment with a unique reference. Commit before
   telling the caller it is booked. Roll back the whole transaction on error.
   On a concurrent conflict, check for a matching request UUID again before
   offering alternatives. If the outcome is uncertain, look up that same
   request before trying again.

PostgreSQL's [range exclusion constraints](https://www.postgresql.org/docs/17/rangetypes.html#RANGETYPES-CONSTRAINT)
guard against simultaneous overlapping confirmed visits for a dentist or a
patient. The interval includes its start and excludes its end. The application
enforces opening hours, service length and time off across tables.

### Cancel an appointment

Mojo asks for the booking reference, patient's full name and phone used to book.
It reads back the reference and waits for an explicit yes before calling
`cancel_appointment(booking_ref, patient_name, phone, confirmed=true)`.
The three details must match the same visit. This check does not prove ownership
of the phone. Refer callers without a reference to staff.

The transaction locks the matching appointment and checks the notice period in
`policies.cancellation_notice_hours`. With the current 24-hour policy, exactly
24 hours qualifies. Later requests go to staff. Only future confirmed visits can
change to `cancelled`. The row stays in the history and the slot becomes available
again. A retry for the same cancelled visit returns success without changing any
other appointment.

## Implementation

| File | Responsibility |
| --- | --- |
| `src/voice_ai/live.py` | Register appointment tools and ask for confirmation before writing. |
| `src/voice_ai/tools/book_appointment.py` | Validate requests, store offers per interaction and run database operations in worker threads. |
| `src/voice_ai/tools/cancel_appointment.py` | Require confirmation, normalize the reference and run cancellation in a worker thread. |
| `src/voice_ai/tools/patient.py` | Normalize names and phone numbers for booking and cancellation. |
| `src/voice_ai/database/appointments.py` | Handle availability, booking and cancellation transactions, including retries. |
| `src/voice_ai/database/connection.py` | Open Psycopg connections from the database environment variables. |

Keep options and retry IDs for the lifetime of the interaction, including
reconnections inside `run_live`. If an option is lost or stale, search again.
For walk-ins, staff should use the same booking logic so the voice assistant
sees the visit immediately.

## Future changes after booking

- **Reschedule** after verification and confirmation. Recheck the new time and
  update the existing appointment in one transaction. A failed change leaves
  the original visit intact. Keep the same booking reference.
- **Complete or mark no-show** through staff action after the visit. Add an
  appointment history table if staff need an audit trail of every change.

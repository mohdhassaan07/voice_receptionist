# Appointment booking for Smile Dental Clinic

This design covers one Hyderabad clinic. Each visit uses one dentist for one
service. A dentist can see one patient at a time. If two dentists share a
single chair, model the chair as another bookable resource before accepting
parallel visits.

The proposed [PostgreSQL schema](appointment-schema.sql) seeds the three
services from [clinic.yaml](../src/voice_ai/knowledge/clinic.yaml). Staff must
supply the dentist roster, services each dentist offers, and weekly shifts.
Until then, Mojo should say the schedule is unavailable and offer staff help.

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

Keep the address, phone, payment methods, opening hours and general policies
in YAML. Have the server read the hours and policies as structured values.
After importing the services, use the database for service names and durations
in both the voice prompt and booking logic. Remove the duplicate YAML list
when integrating. The model should never calculate the end time.

## How Mojo handles a call

```mermaid
sequenceDiagram
    participant C as Caller
    participant M as Mojo
    participant B as Python booking service
    participant P as PostgreSQL
    C->>M: Can I get a cleaning Monday morning?
    M->>B: check_availability(service, date, time window)
    B->>P: Read shifts, service duration, blocks and confirmed visits
    B-->>M: Return up to three available options
    M-->>C: Offer times and ask which works
    C->>M: Select a time and give name and contact number
    M-->>C: Read back service, dentist, date and time. Shall I book it?
    C->>M: Yes
    M->>B: book_appointment(option_id, patient_name, phone)
    B->>P: Recheck and save in one transaction
    alt Commit succeeds
        P-->>B: Confirmed appointment
        B-->>M: Return reference and saved details
        M-->>C: Confirm the time and give the reference
    else Time was taken
        B-->>M: Return slot_unavailable and fresh options
        M-->>C: Ask the caller to choose again
    end
```

### Find available times

Resolve relative dates in `Asia/Kolkata` and read back the full calendar date.
Store actual appointments and blocks as `timestamptz`. Calculate possible
starts on demand. There is no need to fill a table with empty time slots.

1. Find active dentists offering the requested active service. Intersect their
   shifts with the clinic's Monday–Saturday 09:00–20:00 hours. Sunday is closed.
2. Start with a 30-minute grid for the current services. Skip past times.
   Add the service duration and require the entire visit to fit one shift
   and finish by closing time. Filter starts by the caller's preference.
3. Skip any candidate overlapping a clinic block, that dentist's block or
   their confirmed visits. Two intervals overlap when
   `existing_start < candidate_end AND existing_end > candidate_start`.
4. Return a few choices. Keep each option's ID, dentist, service, duration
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
   return the existing booking and its current status. Reject mismatched reuse.
3. Lock the dentist row with `SELECT ... FOR UPDATE`. Recheck the service,
   duration, hours, blocks and appointment conflicts. If details changed,
   ask for a fresh choice. Schedule edits must use the same locking convention.
   For a clinic closure, lock all affected dentists in ID order and flag
   existing bookings for staff review before accepting the closure.
4. Normalize the phone number. Use a verified patient match or create a new
   patient. A shared phone alone cannot identify a patient. If the match is
   ambiguous, ask staff to resolve it without listing other patient names.
5. Insert the confirmed appointment with a unique reference. Commit before
   telling the caller it is booked. Roll back the whole transaction on error.
   On a concurrent conflict, check for a matching request UUID again before
   offering alternatives. If the outcome is uncertain, look up that same
   request before trying again.

PostgreSQL's [range exclusion constraints](https://www.postgresql.org/docs/17/rangetypes.html#RANGETYPES-CONSTRAINT)
guard against simultaneous overlapping confirmed visits for a dentist or a
patient. The interval includes its start and excludes its end. The application
enforces opening hours, service length and time off across tables.

## Changes to the current Python project

| File | Proposed responsibility |
| --- | --- |
| `src/voice_ai/live.py` | Register both tools, declare their parameters and pass session context through the dispatcher. Ask for confirmation before writing. |
| `src/voice_ai/tools/check_availability.py` | Validate the request and return choices with option IDs. |
| `src/voice_ai/tools/book_appointment.py` | Replace the unconditional success response with a call to the booking service. |
| `src/voice_ai/database/appointments.py` | Share availability rules between search and booking. Own the transaction, conflict handling and retry lookup. |
| `src/voice_ai/database/connection.py` | Use Psycopg async connections or run the whole synchronous database operation in a worker thread. |

Keep options and retry IDs for the lifetime of the interaction, including
reconnections inside `run_live`. If an option is lost or stale, search again.
For walk-ins, staff should use the same booking logic so the voice assistant
sees the visit immediately.

## Changes after booking

- **Cancel** after verifying the caller and finding the booking by reference.
  Mark it `cancelled` and keep the row. The YAML specifies 24 hours' notice
  without saying what happens inside that window. Refer late requests to staff
  until the clinic defines the rule.
- **Reschedule** after verification and confirmation. Recheck the new time and
  update the existing appointment in one transaction. A failed change leaves
  the original visit intact. Keep the same booking reference.
- **Complete or mark no-show** through staff action after the visit. Add an
  appointment history table if staff need an audit trail of every change.

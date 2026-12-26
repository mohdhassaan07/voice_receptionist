-- Proposed PostgreSQL 17 schema for one clinic. Apply once to an empty database.
-- This file is a design example. The application does not load it on startup.
BEGIN;

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE patients (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    full_name text NOT NULL CHECK (btrim(full_name) <> ''),
    phone_e164 text NOT NULL CHECK (phone_e164 ~ '^\+[1-9][0-9]{1,14}$'),
    created_at timestamptz NOT NULL DEFAULT now()
);
-- Family members may share a contact number.
CREATE INDEX patients_phone_idx ON patients (phone_e164);

CREATE TABLE dentists (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    full_name text NOT NULL CHECK (btrim(full_name) <> ''),
    active boolean NOT NULL DEFAULT true
);

CREATE TABLE services (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE,
    duration_minutes integer NOT NULL CHECK (duration_minutes > 0),
    active boolean NOT NULL DEFAULT true
);

-- Initial values from knowledge/clinic.yaml. No staff or shifts are assumed.
INSERT INTO services (name, duration_minutes) VALUES
    ('Teeth Cleaning', 30), ('Root Canal', 60), ('Dental Implants', 90);

CREATE TABLE dentist_services (
    dentist_id bigint NOT NULL REFERENCES dentists (id),
    service_id bigint NOT NULL REFERENCES services (id),
    PRIMARY KEY (dentist_id, service_id)
);
CREATE INDEX dentist_services_service_idx ON dentist_services (service_id, dentist_id);

-- Times are local to Hyderabad. Use separate rows for morning and evening shifts.
CREATE TABLE dentist_hours (
    dentist_id bigint NOT NULL REFERENCES dentists (id),
    iso_weekday smallint NOT NULL CHECK (iso_weekday BETWEEN 1 AND 7),
    starts_at time NOT NULL,
    ends_at time NOT NULL,
    PRIMARY KEY (dentist_id, iso_weekday, starts_at),
    CHECK (starts_at < ends_at)
);

-- A NULL dentist_id closes the whole clinic for this interval.
CREATE TABLE schedule_blocks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dentist_id bigint REFERENCES dentists (id),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    CHECK (starts_at < ends_at)
);
CREATE INDEX schedule_blocks_interval_idx ON schedule_blocks
    USING gist (tstzrange(starts_at, ends_at, '[)'));

CREATE TABLE appointments (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    booking_ref text NOT NULL UNIQUE CHECK (btrim(booking_ref) <> ''),
    request_id uuid NOT NULL UNIQUE,
    patient_id bigint NOT NULL REFERENCES patients (id),
    dentist_id bigint NOT NULL,
    service_id bigint NOT NULL,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'confirmed'
        CHECK (status IN ('confirmed', 'cancelled', 'completed', 'no_show')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (dentist_id, service_id)
        REFERENCES dentist_services (dentist_id, service_id),
    CHECK (starts_at < ends_at),
    -- [) allows the next visit to start exactly when this one ends.
    CONSTRAINT appointments_dentist_no_overlap EXCLUDE USING gist (
        dentist_id WITH =,
        tstzrange(starts_at, ends_at, '[)') WITH &&
    ) WHERE (status = 'confirmed'),
    CONSTRAINT appointments_patient_no_overlap EXCLUDE USING gist (
        patient_id WITH =,
        tstzrange(starts_at, ends_at, '[)') WITH &&
    ) WHERE (status = 'confirmed')
);
CREATE INDEX appointments_patient_history_idx ON appointments (patient_id, starts_at);

COMMIT;

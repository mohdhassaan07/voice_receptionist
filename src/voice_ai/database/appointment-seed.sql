-- Sample data for a fresh development database after appointment-schema.sql.
BEGIN;
SET LOCAL TIME ZONE 'Asia/Kolkata';

DO $$
DECLARE
    aisha_id bigint;
    rohan_id bigint;
    cleaning_id bigint;
    root_canal_id bigint;
    implants_id bigint;
    next_monday date := current_date + (8 - extract(isodow FROM current_date)::int);
BEGIN
    -- Skip a second run and keep any existing roster or closures untouched.
    IF EXISTS (SELECT FROM dentists) OR EXISTS (SELECT FROM schedule_blocks) THEN
        RAISE NOTICE 'Sample data skipped. Dentists or schedule blocks already exist.';
        RETURN;
    END IF;

    SELECT id INTO STRICT cleaning_id FROM services WHERE name = 'Teeth Cleaning';
    SELECT id INTO STRICT root_canal_id FROM services WHERE name = 'Root Canal';
    SELECT id INTO STRICT implants_id FROM services WHERE name = 'Dental Implants';

    INSERT INTO dentists (full_name) VALUES ('Dr. Aisha Khan') RETURNING id INTO aisha_id;
    INSERT INTO dentists (full_name) VALUES ('Dr. Rohan Rao') RETURNING id INTO rohan_id;

    INSERT INTO dentist_services (dentist_id, service_id) VALUES
        (aisha_id, cleaning_id),
        (aisha_id, root_canal_id),
        (rohan_id, cleaning_id),
        (rohan_id, implants_id);

    -- Monday through Saturday, with both dentists available from 14:00 to 15:00.
    INSERT INTO dentist_hours (dentist_id, iso_weekday, starts_at, ends_at)
    SELECT aisha_id, weekday, time '09:00', time '15:00' FROM generate_series(1, 6) AS weekday
    UNION ALL
    SELECT rohan_id, weekday, time '14:00', time '20:00' FROM generate_series(1, 6) AS weekday;

    INSERT INTO schedule_blocks (dentist_id, starts_at, ends_at) VALUES
        -- Monday morning leave for Dr. Khan.
        (aisha_id, next_monday + time '10:00', next_monday + time '11:00'),
        -- Wednesday staff meeting for the whole clinic.
        (NULL, (next_monday + 2) + time '14:00', (next_monday + 2) + time '15:00');
END;
$$;

COMMIT;

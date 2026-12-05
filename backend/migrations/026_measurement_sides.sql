-- Left/right girths for forearm, thigh, calf (registration «Замеры» design).
ALTER TABLE body_measurements
    ADD COLUMN IF NOT EXISTS forearm_left_cm NUMERIC(6, 2),
    ADD COLUMN IF NOT EXISTS forearm_right_cm NUMERIC(6, 2),
    ADD COLUMN IF NOT EXISTS thigh_left_cm NUMERIC(6, 2),
    ADD COLUMN IF NOT EXISTS thigh_right_cm NUMERIC(6, 2),
    ADD COLUMN IF NOT EXISTS calf_left_cm NUMERIC(6, 2),
    ADD COLUMN IF NOT EXISTS calf_right_cm NUMERIC(6, 2);

-- Backfill singles from left when present.
UPDATE body_measurements SET forearm_cm = COALESCE(forearm_cm, forearm_left_cm) WHERE forearm_left_cm IS NOT NULL;
UPDATE body_measurements SET thigh_cm = COALESCE(thigh_cm, thigh_left_cm) WHERE thigh_left_cm IS NOT NULL;
UPDATE body_measurements SET calf_cm = COALESCE(calf_cm, calf_left_cm) WHERE calf_left_cm IS NOT NULL;

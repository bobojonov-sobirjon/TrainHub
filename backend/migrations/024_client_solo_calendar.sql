-- Client can self-schedule workouts without a trainer (solo calendar).
ALTER TABLE calendar_events
    ALTER COLUMN trainer_id DROP NOT NULL;

COMMENT ON COLUMN calendar_events.trainer_id IS
    'NULL = client self-scheduled solo event (no coach)';

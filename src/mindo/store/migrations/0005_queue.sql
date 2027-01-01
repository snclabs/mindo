-- Until when the time that was worked on a task is counted in active_seconds, and when its
-- requester was told that it waits for a place.
ALTER TABLE tasks ADD COLUMN counted_at timestamptz;
ALTER TABLE tasks ADD COLUMN told_waiting_at timestamptz;

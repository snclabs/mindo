-- How far the sending of a message has come: a message can take several steps, and may be
-- cut off between any two of them.
ALTER TABLE outbox ADD COLUMN progress jsonb NOT NULL DEFAULT '{}';

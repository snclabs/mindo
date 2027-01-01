-- Whether the sender has been shown that their message was taken in.
ALTER TABLE messages ADD COLUMN acknowledged_at timestamptz;
UPDATE messages SET acknowledged_at = sent_at WHERE direction = 'in' AND triage <> 'pending';
CREATE INDEX ON messages (id) WHERE triage = 'request' AND acknowledged_at IS NULL;

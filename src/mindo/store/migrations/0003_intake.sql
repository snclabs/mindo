-- A message is known by its ID in the messenger, also where its words are not kept.
ALTER TABLE seen_keys ADD COLUMN external_id text;
CREATE UNIQUE INDEX ON seen_keys (conversation_id, external_id);
INSERT INTO seen_keys (conversation_id, ident_key, ident_ordinal, seen_at, via, external_id)
    SELECT conversation_id, ident_key, ident_ordinal, sent_at, 'api', external_id FROM messages
    WHERE external_id IS NOT NULL
    ON CONFLICT (conversation_id, ident_key, ident_ordinal)
    DO UPDATE SET external_id = EXCLUDED.external_id;

-- What decides how a message is dealt with, and what came along with it.
ALTER TABLE messages ADD COLUMN mentions_mindo boolean NOT NULL DEFAULT false;
ALTER TABLE messages ADD COLUMN quoted text;
CREATE INDEX ON messages (id) WHERE triage = 'pending';
ALTER TABLE attachments ADD COLUMN reference text;

-- When everything in a messenger was last fetched to its end. A conversation that shows up
-- later may have begun since then.
ALTER TABLE connections ADD COLUMN last_good_at timestamptz;

-- Since when a conversation is watched. What was written before that is not read.
ALTER TABLE cursors ADD COLUMN watched_from timestamptz;

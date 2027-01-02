-- An approval is for one call: the one that stands in this reply of the LLM under this ID.
-- It is used up when that call begins.
ALTER TABLE approvals ADD COLUMN reply_event bigint;
ALTER TABLE approvals ADD COLUMN call_id text;
ALTER TABLE approvals ADD COLUMN tool text;
ALTER TABLE approvals ADD COLUMN used_at timestamptz;
-- For so many hours it can be answered, from when the first of the messages that ask for it
-- got there.
ALTER TABLE approvals ADD COLUMN hours integer NOT NULL DEFAULT 24;
CREATE UNIQUE INDEX approval_of_one_call ON approvals (task_id, reply_event, call_id);
-- withdrawn: its task has come to an end before anybody answered.
ALTER TABLE approvals DROP CONSTRAINT approvals_status_check;
ALTER TABLE approvals ADD CONSTRAINT approvals_status_check
    CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'withdrawn'));

CREATE OR REPLACE FUNCTION decided_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'pending' AND (NEW.status, NEW.decided_at, NEW.decided_by)
        IS DISTINCT FROM (OLD.status, OLD.decided_at, OLD.decided_by) THEN
        RAISE EXCEPTION 'approval % is decided already', OLD.number;
    END IF;
    IF (NEW.number, NEW.kind, NEW.task_id, NEW.action_id, NEW.proposal_id, NEW.what, NEW.why,
            NEW.reversible, NEW.args_fingerprint, NEW.reply_event, NEW.call_id, NEW.tool)
        IS DISTINCT FROM (OLD.number, OLD.kind, OLD.task_id, OLD.action_id, OLD.proposal_id,
            OLD.what, OLD.why, OLD.reversible, OLD.args_fingerprint, OLD.reply_event,
            OLD.call_id, OLD.tool) THEN
        RAISE EXCEPTION 'what approval % is for does not change', OLD.number;
    END IF;
    IF NEW.used_at IS DISTINCT FROM OLD.used_at
        AND (OLD.used_at IS NOT NULL OR NEW.status <> 'approved') THEN
        RAISE EXCEPTION 'approval % cannot be used', OLD.number;
    END IF;
    RETURN NEW;
END $$;

-- The messages with which an approval was asked for. dropped: it was decided before the
-- message went out.
ALTER TABLE outbox ADD COLUMN approval_id bigint REFERENCES approvals;
CREATE INDEX ON outbox (approval_id) WHERE approval_id IS NOT NULL;
ALTER TABLE outbox DROP CONSTRAINT outbox_status_check;
ALTER TABLE outbox ADD CONSTRAINT outbox_status_check
    CHECK (status IN ('pending', 'sent', 'failed', 'dropped'));

-- Who it is that mindo talks to alone in a conversation.
ALTER TABLE conversations ADD COLUMN person text;

-- When a message was put there, by which one that was cut off can be found again.
ALTER TABLE outbox ADD COLUMN put_at timestamptz NOT NULL DEFAULT clock_timestamp();

-- When all of it had got there, by the clock that dates what people write there: only what
-- was written after that can be an answer to it.
ALTER TABLE outbox ADD COLUMN sent_there timestamptz;

-- The first schema. A file here is never changed once it has been released: what comes
-- later goes into a file of its own, and leaves every row where it is.

CREATE TABLE conversations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    messenger text NOT NULL,
    external_id text,
    screen_name text,
    kind text NOT NULL CHECK (kind IN ('channel', 'dm', 'one_to_one')),
    watch boolean NOT NULL DEFAULT false,
    report boolean NOT NULL DEFAULT false,
    trust_by_conversation boolean NOT NULL DEFAULT false,
    approver text,
    CHECK (external_id IS NOT NULL OR screen_name IS NOT NULL),
    UNIQUE (messenger, external_id)
);
CREATE UNIQUE INDEX ON conversations (messenger, screen_name) WHERE external_id IS NULL;

CREATE TABLE incidents (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    watch_name text NOT NULL,
    opened_at timestamptz NOT NULL DEFAULT now(),
    thread_ref text,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'handed_over')),
    fix_attempts integer NOT NULL DEFAULT 0,
    resolved_at timestamptz
);
CREATE UNIQUE INDEX ON incidents (watch_name) WHERE status <> 'resolved';

CREATE TABLE proposals (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target text NOT NULL,
    kind text NOT NULL,
    evidence_fingerprint text NOT NULL,
    status text NOT NULL DEFAULT 'proposed'
        CHECK (status IN ('proposed', 'approved', 'rejected')),
    approval_id bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (target, kind, evidence_fingerprint)
);

CREATE TABLE messages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id bigint NOT NULL REFERENCES conversations,
    direction text NOT NULL CHECK (direction IN ('in', 'out')),
    external_id text,
    ident_key text NOT NULL,
    ident_ordinal integer NOT NULL DEFAULT 0,
    read_via text CHECK (read_via IN ('api', 'structure', 'vision', 'ocr')),
    sender_key text,
    sender_name text,
    sent_at timestamptz NOT NULL,
    body text,
    thread_ref text,
    triage text NOT NULL DEFAULT 'n/a'
        CHECK (triage IN ('request', 'not_request', 'unsure', 'pending', 'n/a')),
    task_id bigint,
    UNIQUE (conversation_id, external_id),
    UNIQUE (conversation_id, ident_key, ident_ordinal)
);

CREATE TABLE tasks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('request', 'fix', 'proposal')),
    request_message_id bigint REFERENCES messages,
    incident_id bigint REFERENCES incidents,
    proposal_id bigint REFERENCES proposals,
    requester_key text NOT NULL,
    conversation_id bigint REFERENCES conversations,
    thread_ref text,
    status text NOT NULL,
    plan jsonb,
    done_criteria jsonb,
    steps_used integer NOT NULL DEFAULT 0,
    active_seconds double precision NOT NULL DEFAULT 0,
    tokens_used bigint NOT NULL DEFAULT 0,
    verify_failures integer NOT NULL DEFAULT 0,
    lease_owner text,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    stop_requested_at timestamptz,
    stop_requested_by text,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON tasks (status, lease_until);
ALTER TABLE messages ADD FOREIGN KEY (task_id) REFERENCES tasks;
CREATE INDEX ON messages (task_id);

CREATE TABLE jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('check_command', 'cleanup_workspace')),
    payload jsonb NOT NULL,
    status text NOT NULL,
    lease_owner text,
    lease_until timestamptz,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON jobs (status, lease_until);

CREATE TABLE sandboxes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint REFERENCES tasks ON DELETE CASCADE,
    job_id bigint REFERENCES jobs ON DELETE CASCADE,
    container_id text,
    proxy_user text NOT NULL UNIQUE,
    proxy_secret_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    removed_at timestamptz,
    CHECK (num_nonnulls(task_id, job_id) = 1)
);

CREATE TABLE seen_keys (
    conversation_id bigint NOT NULL REFERENCES conversations,
    ident_key text NOT NULL,
    ident_ordinal integer NOT NULL DEFAULT 0,
    seen_at timestamptz NOT NULL DEFAULT now(),
    via text NOT NULL CHECK (via IN ('api', 'web', 'desktop')),
    PRIMARY KEY (conversation_id, ident_key, ident_ordinal)
);

CREATE TABLE cursors (
    conversation_id bigint NOT NULL REFERENCES conversations,
    thread_ref text NOT NULL DEFAULT '',  -- '' is the conversation itself
    last_external_id text,
    last_seen_at timestamptz,
    last_good_at timestamptz,
    PRIMARY KEY (conversation_id, thread_ref)
);

CREATE TABLE task_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks,
    kind text NOT NULL,
    actor text NOT NULL,
    payload jsonb NOT NULL,
    at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX ON task_events (task_id, id);

CREATE TABLE actions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks,
    kind text NOT NULL,
    target text NOT NULL,
    args_fingerprint text NOT NULL,
    intent_at timestamptz NOT NULL DEFAULT now(),
    result_at timestamptz,
    result jsonb
);
CREATE INDEX ON actions (task_id);

CREATE TABLE outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint REFERENCES tasks,
    conversation_id bigint NOT NULL REFERENCES conversations,
    thread_ref text,
    body text NOT NULL,
    files jsonb NOT NULL DEFAULT '[]',
    client_tag text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    not_before timestamptz,
    error text,
    intent_at timestamptz,
    sent_at timestamptz,
    external_id text
);
CREATE INDEX ON outbox (id) WHERE status = 'pending';

CREATE TABLE approvals (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    number bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    kind text NOT NULL CHECK (kind IN ('action', 'proposal', 'external_access')),
    task_id bigint REFERENCES tasks,
    action_id bigint REFERENCES actions,
    proposal_id bigint REFERENCES proposals,
    what text NOT NULL,
    why text,
    reversible text NOT NULL CHECK (reversible IN ('yes', 'no', 'unknown')),
    args_fingerprint text NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'expired')),
    requested_at timestamptz NOT NULL DEFAULT now(),
    decided_at timestamptz,
    decided_by text,
    message_ref text
);
ALTER TABLE proposals ADD FOREIGN KEY (approval_id) REFERENCES approvals;

CREATE TABLE egress_grants (
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    host text NOT NULL,
    command_fingerprint text NOT NULL,
    -- One grant for one approval.
    approval_id bigint PRIMARY KEY REFERENCES approvals ON DELETE CASCADE,
    used_at timestamptz
);

CREATE TABLE artifacts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks,
    doc_key text NOT NULL,
    kind text NOT NULL,
    name text NOT NULL,
    version integer NOT NULL,
    spec jsonb,
    path text NOT NULL,
    sha256 text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (doc_key, version)
);

CREATE TABLE attachments (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id bigint NOT NULL REFERENCES messages,
    name text NOT NULL,
    size bigint,
    path text,
    status text NOT NULL
);

CREATE TABLE watch_state (
    watch_name text PRIMARY KEY,
    last_result text CHECK (last_result IN ('ok', 'bad', 'unknown')),
    consecutive_bad integer NOT NULL DEFAULT 0,
    last_checked_at timestamptz
);

CREATE TABLE check_results (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    watch_name text NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    result text NOT NULL CHECK (result IN ('ok', 'bad', 'unknown')),
    detail text
);
CREATE INDEX ON check_results (watch_name, at);

CREATE TABLE llm_usage (
    day date NOT NULL,
    llm_name text NOT NULL,
    input_tokens bigint NOT NULL DEFAULT 0,
    output_tokens bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (day, llm_name)
);

CREATE TABLE connections (
    messenger text PRIMARY KEY,
    mode text CHECK (mode IN ('api', 'web', 'desktop')),
    status text NOT NULL,
    consecutive_failures integer NOT NULL DEFAULT 0,
    switched_at timestamptz,
    reason text
);

CREATE TABLE executors (
    name text PRIMARY KEY,
    os text,
    connected_at timestamptz,
    last_seen_at timestamptz
);

CREATE TABLE heartbeats (
    role text NOT NULL,
    instance text NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (role, instance)
);

CREATE TABLE registry_status (
    kind text NOT NULL
        CHECK (kind IN ('llm', 'mcp', 'api', 'messenger', 'resource', 'executor')),
    name text NOT NULL,
    status text NOT NULL,
    detail text,
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, name)
);

CREATE TABLE audit_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind text NOT NULL,
    actor text NOT NULL,
    subject text,
    detail jsonb
);

CREATE TABLE egress_log (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    task_id bigint,
    host text NOT NULL,
    allowed boolean NOT NULL
);

-- What was recorded is not changed afterwards, and goes only once it is older than it has
-- to be kept: the clean-up sets mindo.expiring in its own transaction.
CREATE FUNCTION only_added_to() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_setting('mindo.expiring', true) = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'rows of % are only added', TG_TABLE_NAME;
END $$;
CREATE TRIGGER only_added_to BEFORE UPDATE OR DELETE ON task_events
    FOR EACH ROW EXECUTE FUNCTION only_added_to();
CREATE TRIGGER only_added_to BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION only_added_to();
CREATE TRIGGER not_emptied BEFORE TRUNCATE ON task_events EXECUTE FUNCTION only_added_to();
CREATE TRIGGER not_emptied BEFORE TRUNCATE ON audit_log EXECUTE FUNCTION only_added_to();

-- An approval is decided once, by the first who answers, and stays about what was asked.
CREATE FUNCTION decided_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'pending' AND (NEW.status, NEW.decided_at, NEW.decided_by)
        IS DISTINCT FROM (OLD.status, OLD.decided_at, OLD.decided_by) THEN
        RAISE EXCEPTION 'approval % is decided already', OLD.number;
    END IF;
    IF (NEW.number, NEW.kind, NEW.task_id, NEW.action_id, NEW.proposal_id, NEW.what, NEW.why,
            NEW.reversible, NEW.args_fingerprint)
        IS DISTINCT FROM (OLD.number, OLD.kind, OLD.task_id, OLD.action_id, OLD.proposal_id,
            OLD.what, OLD.why, OLD.reversible, OLD.args_fingerprint) THEN
        RAISE EXCEPTION 'what approval % is for does not change', OLD.number;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER decided_once BEFORE UPDATE ON approvals
    FOR EACH ROW EXECUTE FUNCTION decided_once();

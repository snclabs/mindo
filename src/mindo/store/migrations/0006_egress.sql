-- An approved transfer is open only for the one command it was approved for: that command
-- has a name and a secret of its own for the proxy, which end with it.
ALTER TABLE egress_grants ADD COLUMN proxy_user text UNIQUE;
ALTER TABLE egress_grants ADD COLUMN proxy_secret_hash text;
ALTER TABLE egress_grants ADD COLUMN ends_at timestamptz;
CREATE INDEX ON egress_log (task_id, id);

-- What tells this database from every other one. What is kept outside of it, such as the
-- files of a workspace, carries this.
CREATE TABLE identity (
    one boolean PRIMARY KEY DEFAULT true CHECK (one),
    id text NOT NULL DEFAULT replace(gen_random_uuid()::text, '-', '')
);
INSERT INTO identity DEFAULT VALUES;

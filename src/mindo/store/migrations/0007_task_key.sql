-- What tells a task from every other one that ever has the same number: a database that is
-- set back to how it was before gives out some numbers again.
ALTER TABLE tasks ADD COLUMN key text NOT NULL UNIQUE
    DEFAULT replace(gen_random_uuid()::text, '-', '');

-- What a task had used up when somebody let it go on that had reached a limit: from there on
-- it may use as much again.
ALTER TABLE tasks ADD COLUMN steps_before integer NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN seconds_before double precision NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN tokens_before bigint NOT NULL DEFAULT 0;

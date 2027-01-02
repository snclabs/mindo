-- How often in a row a document of this kind did not pass its check in a task.
CREATE TABLE failed_documents (
    task_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    kind text NOT NULL,
    times integer NOT NULL,
    PRIMARY KEY (task_id, kind)
);

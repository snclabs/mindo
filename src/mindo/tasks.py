"""What a task can be in the middle of."""

from enum import StrEnum


class TaskStatus(StrEnum):
    """The status of a task. Only a running one takes up one of the places for tasks that
    are worked on at the same time."""

    QUEUED = "queued"
    RUNNING = "running"
    WAITING_ANSWER = "waiting_answer"
    WAITING_APPROVAL = "waiting_approval"
    AT_LIMIT = "at_limit"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


WAITING = (TaskStatus.WAITING_ANSWER, TaskStatus.WAITING_APPROVAL, TaskStatus.AT_LIMIT)
UNFINISHED = (TaskStatus.RUNNING, *WAITING, TaskStatus.QUEUED)

from dataclasses import dataclass
from enum import StrEnum, auto


class State(StrEnum):
    AWAITING_APPROVAL = auto()
    QUEUED = auto()
    RUNNING = auto()
    VERIFYING = auto()
    REVIEWING = auto()
    AWAITING_HUMAN = auto()
    DONE = auto()
    ESCALATED = auto()
    CANCELLED = auto()


S = State
TRANSITIONS: dict[State, frozenset[State]] = {
    S.AWAITING_APPROVAL: frozenset({S.QUEUED, S.CANCELLED}),
    S.QUEUED: frozenset({S.RUNNING, S.ESCALATED, S.CANCELLED}),
    S.RUNNING: frozenset({S.VERIFYING, S.REVIEWING, S.QUEUED, S.ESCALATED, S.CANCELLED}),
    S.VERIFYING: frozenset({S.REVIEWING, S.QUEUED, S.ESCALATED, S.CANCELLED}),
    S.REVIEWING: frozenset({S.AWAITING_HUMAN, S.QUEUED, S.ESCALATED, S.CANCELLED}),
    S.AWAITING_HUMAN: frozenset({S.DONE, S.QUEUED, S.CANCELLED}),
    S.ESCALATED: frozenset({S.QUEUED, S.CANCELLED}),
    S.DONE: frozenset(),
    S.CANCELLED: frozenset(),
}
del S


class InvalidTransition(Exception):
    pass


@dataclass(frozen=True)
class Task:
    id: int
    repo: str
    cls: str
    title: str
    statement: str
    acceptance: str
    verify_cmd: str | None
    state: State
    attempts: int
    ladder_step: int
    review_retries: int
    pinned_vendor: str | None
    author_vendor: str | None
    branch: str | None
    worktree: str | None
    summary: str
    last_failure: str
    pr_url: str | None
    state_since: float
    created: float
    after: tuple[int, ...] = ()   # ids of tasks that must be done before this one starts
    spec: str | None = None       # repo-relative path of the spec this task implements


@dataclass(frozen=True)
class Run:
    id: int
    task_id: int
    kind: str  # 'work' | 'review' | 'compress' | 'polish'
    attempt: int
    vendor: str
    model: str
    effort: str
    pid: int | None
    started: float
    ended: float | None
    exit_code: int | None
    outcome: str | None
    tokens: int | None

"""Role reports: the one fenced ```json block each role ends its final message with."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError


class _Report(BaseModel):
    # strict: a QA box that writes `"passed": "yes"` has not passed anything.
    model_config = ConfigDict(strict=True, extra="ignore")


class PmReport(_Report):
    spec: str
    acceptance_criteria: list[str]
    slug: str = ""  # kebab-case name for the branch; empty = keep the task id


class ArchitectReport(_Report):
    plan: str


class CoderReport(_Report):
    summary: str
    pr_title: str = ""  # commit-style, follows the repo's commitlint; empty = use the request
    pr_body: str = ""  # short, with a checklist; empty = use the spec
    risk: str = ""  # low | medium | high; anything else is ignored
    follow_ups: list[str] = []  # work found outside the task: what, file:line, why


class CriterionResult(_Report):
    n: int  # 1-based, in the task's acceptance_criteria order
    met: bool
    evidence: str = ""  # met: the CI job or file:line that proves it; unmet: why not


class QaReport(_Report):
    passed: bool
    report: str
    criteria: list[CriterionResult] = []
    follow_ups: list[str] = []


class ReviewReport(_Report):
    verdict: Literal["approve", "changes", "redesign"]
    risk: str = ""  # set only to correct the coder's level
    notes: str
    follow_ups: list[str] = []


_OPEN = re.compile(r"```json\b", re.IGNORECASE)
_CLOSE = re.compile(r"```")


def parse_report[T: _Report](text: str | None, model: type[T]) -> T | None:
    """The last fenced json block in `text` as `model`, or None.

    Starts at the last ```json fence; closing fences are tried from the end backwards, so
    fences quoted inside strings or a stray fence after the block do not lose the report.
    """
    if not text:
        return None
    opens = list(_OPEN.finditer(text))
    if not opens:
        return None
    rest = text[opens[-1].end() :]
    for close in reversed(list(_CLOSE.finditer(rest))):
        try:
            # strict=False: models leave raw newlines inside markdown strings
            return model.model_validate(json.loads(rest[: close.start()].strip(), strict=False))
        except (json.JSONDecodeError, ValidationError):
            continue
    return None


class PlannedProject(_Report):
    slug: str
    title: str
    description: str
    context: str = ""


class PlannedObjective(_Report):
    goal: str
    why_now: str = ""
    done_when: list[str]
    not_doing: list[str] = []


class PlannedTask(_Report):
    id: str
    title: str
    description: str
    target_repo: str
    context: str = ""
    acceptance_criteria: list[str]
    depends_on: list[str] = []
    open_questions: list[str] = []


class PlannerReport(_Report):
    project: PlannedProject
    objective: PlannedObjective
    tasks: list[PlannedTask]


class FoldedTask(_Report):
    """The full new state of one listed task."""

    id: str
    title: str
    context: str
    acceptance_criteria: list[str]
    target_repo: str
    depends_on: list[str]
    open_questions: list[str]
    cancelled: bool = False
    reason: str = ""
    note: str = ""


class FollowUpDecision(_Report):
    task: str  # the task whose follow_ups holds the entry
    entry: int  # 1-based, in that task's follow_ups
    action: Literal["draft", "add", "skip"]
    into: str = ""  # add: the draft or ready task that takes it
    why: str = ""  # skip: the reason
    new_task: PlannedTask | None = None  # draft: the task, under a new id


class FollowUpsReport(_Report):
    decisions: list[FollowUpDecision]


class FoldReport(_Report):
    tasks: list[FoldedTask]  # unlisted tasks stay as they are

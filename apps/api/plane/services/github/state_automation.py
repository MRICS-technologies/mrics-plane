# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""GitHub branch / PR / review events -> Plane work-item state.

`decide_transition` is the whole rule table: a pure function over small
dataclasses, no ORM. See docs/github-integration/state-automation.md.
"""

import re
from dataclasses import dataclass
from datetime import datetime

# Forward order by group, then `sequence` inside a group. Completed and
# cancelled items are never moved (humans win, D6).
_GROUP_RANK = {"triage": 0, "backlog": 1, "unstarted": 2, "started": 3, "completed": 4}
_NEVER_MOVED = {"completed", "cancelled"}
# The two explicit "back to work" rules may move an item backward; every
# other rule only moves it forward.
_BACKWARD_RULES = {"branch_linked_back", "changes_requested", "reopened"}


@dataclass(frozen=True)
class StateInfo:
    id: object
    group: str
    sequence: float
    # Deleted, triage, or not a state of the item's project: never moved to.
    missing: bool = False


@dataclass(frozen=True)
class AutomationSettings:
    enabled: bool = False
    branch_linked: StateInfo | None = None
    ready_for_review: StateInfo | None = None
    changes_requested: StateInfo | None = None
    approved: StateInfo | None = None
    merged: StateInfo | None = None
    merge_rule: str = "all_linked"
    target_branch: str = ""


@dataclass(frozen=True)
class EventContext:
    is_draft: bool = False
    merged: bool = False
    base_ref: str = ""
    default_branch: str = ""
    # The item's other live PR links (any repo) that are still open.
    other_open_prs: int = 0
    detected_via: str = "branch"
    # The PR title/body says "Closes <this item>".
    closes_item: bool = False
    moved_back_by_close: bool = False
    review_submitted_at: datetime | None = None
    last_review_submitted_at: datetime | None = None


@dataclass(frozen=True)
class Transition:
    # The settings rule that fired: its target is the `<rule>_state` field.
    rule: str
    state: StateInfo


def names_item(text, identifier, sequence_id):
    """`Closes/Fixes/Resolves <IDENT>-<n>` (GitHub's keywords) naming this item."""
    pattern = rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+{re.escape(identifier)}-{sequence_id}\b"
    return re.search(pattern, text or "", re.IGNORECASE) is not None


def _rank(state):
    return (_GROUP_RANK.get(state.group, -1), state.sequence)


def _review_is_stale(context):
    last = context.last_review_submitted_at
    return last is not None and (context.review_submitted_at is None or context.review_submitted_at <= last)


def _merge_moves(settings, context):
    if context.base_ref != (settings.target_branch or context.default_branch):
        return False
    if context.other_open_prs:
        return False
    if settings.merge_rule == "closes_only" or context.detected_via == "title":
        return context.closes_item
    return True


def _rule(current, event, settings, context):
    """The rule that applies to this event (a `_TARGET` key), or None."""
    is_review_state = settings.ready_for_review is not None and current.id == settings.ready_for_review.id
    if event == "branch_linked":
        return "branch_linked" if current.group in ("backlog", "unstarted") else None
    if event in ("opened", "ready_for_review"):
        return None if context.is_draft else "ready_for_review"
    if event == "converted_to_draft" or (event == "closed" and not context.merged):
        return "branch_linked_back" if is_review_state else None
    if event == "closed":
        return "merged" if _merge_moves(settings, context) else None
    if event == "reopened":
        in_started_target = settings.branch_linked is not None and current.id == settings.branch_linked.id
        return "reopened" if context.moved_back_by_close and in_started_target and not context.is_draft else None
    if event in ("review_changes_requested", "review_approved"):
        if _review_is_stale(context):
            return None
        if event == "review_approved":
            return "approved"
        return "changes_requested" if current.group == "started" else None
    return None


# Rule name -> the settings field holding its target state.
_TARGET = {
    "branch_linked": "branch_linked",
    "branch_linked_back": "branch_linked",
    "ready_for_review": "ready_for_review",
    "reopened": "ready_for_review",
    "changes_requested": "changes_requested",
    "approved": "approved",
    "merged": "merged",
}


def decide_transition(current, event, settings, context):
    """The state an item in `current` moves to on `event`, or None.

    `event` is "branch_linked", a `pull_request` action ("opened",
    "closed", ...; `context.merged` tells a merge), or "review_<state>".
    A returned state with `missing=True` must not be used: the caller
    clears that setting and notes it (case 9).
    """
    if not settings.enabled or current is None or current.group in _NEVER_MOVED:
        return None
    rule = _rule(current, event, settings, context)
    if rule is None:
        return None
    field = _TARGET[rule]
    target = getattr(settings, field)
    if target is None:
        return None
    if target.missing:
        return Transition(field, target)
    if target.id == current.id:
        return None
    if rule not in _BACKWARD_RULES and _rank(target) <= _rank(current):
        return None
    return Transition(field, target)

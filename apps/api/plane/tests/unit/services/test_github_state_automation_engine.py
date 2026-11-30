# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Table tests for the pure GitHub state automation engine.

Case numbers refer to §4 of the product plan (github-pr-state-sync-plan.md);
the webhook/DB side of each case is in
plane/tests/contract/api/test_github_state_automation.py.
"""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from plane.services.github.state_automation import (
    AutomationSettings,
    EventContext,
    StateInfo,
    Transition,
    decide_transition,
    names_item,
)

pytestmark = pytest.mark.unit

TRIAGE = StateInfo(id="triage", group="triage", sequence=65000)
BACKLOG = StateInfo(id="backlog", group="backlog", sequence=15000)
TODO = StateInfo(id="todo", group="unstarted", sequence=25000)
IN_PROGRESS = StateInfo(id="in-progress", group="started", sequence=35000)
IN_REVIEW = StateInfo(id="in-review", group="started", sequence=36000)
APPROVED = StateInfo(id="approved", group="started", sequence=37000)
TESTING = StateInfo(id="testing", group="started", sequence=38000)
DONE = StateInfo(id="done", group="completed", sequence=45000)
CANCELLED = StateInfo(id="cancelled", group="cancelled", sequence=55000)

SETTINGS = AutomationSettings(
    enabled=True,
    branch_linked=IN_PROGRESS,
    ready_for_review=IN_REVIEW,
    changes_requested=TODO,
    approved=APPROVED,
    merged=DONE,
)
MERGE = EventContext(merged=True, base_ref="main", default_branch="main")
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)

EVERY_EVENT = [
    ("branch_linked", EventContext()),
    ("opened", EventContext()),
    ("ready_for_review", EventContext()),
    ("converted_to_draft", EventContext()),
    ("closed", EventContext()),
    ("closed", MERGE),
    ("reopened", EventContext(moved_back_by_close=True)),
    ("review_changes_requested", EventContext()),
    ("review_approved", EventContext()),
]


def decide(current, event, context=None, settings=SETTINGS):
    return decide_transition(current, event, settings, context or EventContext())


def test_case_8_disabled_project_never_moves():
    disabled = replace(SETTINGS, enabled=False)
    for event, context in EVERY_EVENT:
        assert decide(TODO, event, context, disabled) is None
        assert decide(IN_REVIEW, event, context, disabled) is None


@pytest.mark.parametrize("current", [DONE, CANCELLED])
def test_case_2_and_6_completed_and_cancelled_are_never_moved(current):
    for event, context in EVERY_EVENT:
        assert decide(current, event, context) is None


def test_branch_linked_moves_only_backlog_and_unstarted_items():
    assert decide(BACKLOG, "branch_linked") == Transition("branch_linked", IN_PROGRESS)
    assert decide(TODO, "branch_linked") == Transition("branch_linked", IN_PROGRESS)
    assert decide(TRIAGE, "branch_linked") is None
    assert decide(IN_REVIEW, "branch_linked") is None


def test_case_17_draft_open_and_noise_actions_change_nothing():
    assert decide(IN_PROGRESS, "opened", EventContext(is_draft=True)) is None
    for action in ("synchronize", "edited", "labeled", "assigned", "review_requested"):
        assert decide(IN_PROGRESS, action) is None


def test_case_17_ready_for_review_and_non_draft_open_move_to_review_state():
    assert decide(IN_PROGRESS, "ready_for_review") == Transition("ready_for_review", IN_REVIEW)
    assert decide(TODO, "opened") == Transition("ready_for_review", IN_REVIEW)


def test_case_5_ready_for_review_never_pulls_a_later_state_back():
    assert decide(TESTING, "ready_for_review") is None
    assert decide(IN_REVIEW, "opened") is None


def test_case_7_item_reopened_by_a_human_moves_again():
    # A human moved it from Done back to Todo: it is a normal item again.
    assert decide(TODO, "ready_for_review") == Transition("ready_for_review", IN_REVIEW)


def test_ready_for_review_without_a_review_target_does_nothing():
    assert decide(IN_PROGRESS, "ready_for_review", settings=replace(SETTINGS, ready_for_review=None)) is None


def test_case_18_back_to_draft_returns_to_started_only_from_the_review_state():
    assert decide(IN_REVIEW, "converted_to_draft") == Transition("branch_linked", IN_PROGRESS)
    assert decide(TESTING, "converted_to_draft") is None
    assert decide(TODO, "converted_to_draft") is None


def test_case_19_closed_unmerged_returns_to_started_only_from_the_review_state():
    assert decide(IN_REVIEW, "closed") == Transition("branch_linked", IN_PROGRESS)
    assert decide(TESTING, "closed") is None


def test_case_19_reopen_restores_review_only_after_the_close_rule_moved_it():
    assert decide(IN_PROGRESS, "reopened", EventContext(moved_back_by_close=True)) == Transition(
        "ready_for_review", IN_REVIEW
    )
    assert decide(IN_PROGRESS, "reopened") is None
    assert decide(TESTING, "reopened", EventContext(moved_back_by_close=True)) is None
    assert decide(IN_PROGRESS, "reopened", EventContext(moved_back_by_close=True, is_draft=True)) is None


@pytest.mark.parametrize("current", [IN_PROGRESS, IN_REVIEW, APPROVED, TESTING])
def test_case_26a_changes_requested_sends_any_started_item_back_to_todo(current):
    assert decide(current, "review_changes_requested") == Transition("changes_requested", TODO)


@pytest.mark.parametrize("current", [TRIAGE, BACKLOG, TODO])
def test_case_26b_changes_requested_never_moves_an_item_already_in_todo_or_earlier(current):
    assert decide(current, "review_changes_requested") is None


def test_approved_is_forward_only():
    assert decide(IN_REVIEW, "review_approved") == Transition("approved", APPROVED)
    assert decide(TESTING, "review_approved") is None


@pytest.mark.parametrize("event", ["review_commented", "review_dismissed"])
def test_case_25_and_26_dismissed_or_comment_only_reviews_change_nothing(event):
    assert decide(IN_REVIEW, event) is None


def test_case_24_only_the_latest_review_per_item_counts():
    newer = EventContext(review_submitted_at=NOW, last_review_submitted_at=NOW - timedelta(minutes=5))
    older = EventContext(review_submitted_at=NOW - timedelta(minutes=5), last_review_submitted_at=NOW)
    same = EventContext(review_submitted_at=NOW, last_review_submitted_at=NOW)
    assert decide(IN_REVIEW, "review_approved", newer) == Transition("approved", APPROVED)
    assert decide(IN_REVIEW, "review_approved", older) is None
    assert decide(IN_REVIEW, "review_changes_requested", older) is None
    # The same review seen again (a manual redelivery) is not newer either.
    assert decide(IN_REVIEW, "review_changes_requested", same) is None


def test_merge_into_the_default_branch_moves_to_done():
    assert decide(IN_REVIEW, "closed", MERGE) == Transition("merged", DONE)
    assert decide(TODO, "closed", MERGE) == Transition("merged", DONE)


def test_case_20_merge_into_another_branch_does_not_move():
    assert decide(IN_REVIEW, "closed", replace(MERGE, base_ref="staging")) is None


def test_target_branch_setting_overrides_the_default_branch():
    settings = replace(SETTINGS, target_branch="release")
    assert decide(IN_REVIEW, "closed", MERGE, settings) is None
    assert decide(IN_REVIEW, "closed", replace(MERGE, base_ref="release"), settings) == Transition("merged", DONE)


def test_case_12_title_only_match_needs_a_closes_keyword_to_reach_done():
    title_only = replace(MERGE, detected_via="title")
    assert decide(IN_REVIEW, "closed", title_only) is None
    assert decide(IN_REVIEW, "closed", replace(title_only, closes_item=True)) == Transition("merged", DONE)
    # Title-only matches still move for open/review (D4 only gates Done).
    assert decide(IN_PROGRESS, "ready_for_review", EventContext(detected_via="title")) == Transition(
        "ready_for_review", IN_REVIEW
    )


def test_closes_only_merge_rule_moves_only_items_named_with_closes():
    settings = replace(SETTINGS, merge_rule="closes_only")
    assert decide(IN_REVIEW, "closed", MERGE, settings) is None
    assert decide(IN_REVIEW, "closed", replace(MERGE, closes_item=True), settings) == Transition("merged", DONE)


def test_case_11_item_waits_for_its_last_open_pr_before_done():
    assert decide(IN_REVIEW, "closed", replace(MERGE, other_open_prs=1)) is None


def test_null_target_is_do_nothing():
    assert decide(TODO, "branch_linked", settings=replace(SETTINGS, branch_linked=None)) is None
    assert decide(IN_REVIEW, "closed", MERGE, replace(SETTINGS, merged=None)) is None


def test_case_9_a_deleted_target_is_reported_instead_of_used():
    gone = replace(DONE, missing=True)
    assert decide(IN_REVIEW, "closed", MERGE, replace(SETTINGS, merged=gone)) == Transition("merged", gone)


@pytest.mark.parametrize(
    "text",
    ["Closes TP-7", "fixes: tp-7", "Resolved TP-7.", "body\nFIX TP-7 and more", "close  TP-7", "Fixed:  TP-7"],
)
def test_case_12_closes_keyword_names_the_item(text):
    assert names_item(text, "TP", 7)


@pytest.mark.parametrize(
    "text",
    ["TP-7", "Closes TP-70", "Closes TP-17", "encloses TP-7", "Closes #7", "Closes XTP-7", "Closes OTHER-7", ""],
)
def test_closes_keyword_does_not_match_other_items(text):
    assert not names_item(text, "TP", 7)

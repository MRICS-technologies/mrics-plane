# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""GitHub branch / PR / review events -> Plane work-item state.

`decide_transition` is the whole rule table: a pure function over small
dataclasses, no ORM. See docs/github-integration/state-automation.md.
"""

import json
import re
from dataclasses import dataclass
from functools import partial
from html import escape

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from plane.bgtasks.issue_activities_task import issue_activity
from plane.db.models import Account, Issue, IssueActivity, IssueComment, State
from plane.db.models.integration.github_sync import GithubStateAutomation, IssueGitLink
from plane.db.models.time_tracking import (
    active_auto_state_worklog,
    auto_state_actor_id,
    lock_issue_for_transition,
    sync_auto_state_worklog,
)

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
    # A review event: no later review was already applied to this item (case 24).
    latest_review: bool = True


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
        if not context.latest_review:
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


# ---------------------------------------------------------------------------
# DB side: load the dataclasses, apply a decision to a locked item.
# Everything below runs inside the caller's transaction.
# ---------------------------------------------------------------------------

TARGET_FIELDS = ("branch_linked", "ready_for_review", "changes_requested", "approved", "merged")
# On a public repository any GitHub account can submit a review. These
# associations are trusted outright; GitHub reports a private org member as
# NONE or CONTRIBUTOR, so automate_review also trusts any reviewer on a
# private repo and reviewers linked to a member of the item's workspace.
TRUSTED_REVIEWERS = {"OWNER", "MEMBER", "COLLABORATOR"}
SKIPPED_NOTE = "GitHub automation skipped: the target state was deleted"


def _state_info(state, project_id):
    return StateInfo(
        id=state.id,
        group=state.group,
        sequence=state.sequence,
        missing=state.deleted_at is not None or state.project_id != project_id or state.group == "triage",
    )


def load_settings(project_id):
    """The project's settings; no row means automation is off (D1)."""
    row = GithubStateAutomation.objects.filter(project_id=project_id).first()
    if row is None:
        return AutomationSettings()
    ids = {field: getattr(row, f"{field}_state_id") for field in TARGET_FIELDS}
    # all_state_objects: a soft-deleted target must be seen to be reported.
    states = {state.id: state for state in State.all_state_objects.filter(pk__in=[i for i in ids.values() if i])}
    targets = {
        field: _state_info(states[state_id], project_id) if state_id in states else None
        for field, state_id in ids.items()
    }
    return AutomationSettings(
        enabled=row.enabled, merge_rule=row.merge_rule, target_branch=row.target_branch, **targets
    )


def default_targets(project_id):
    """D3: the targets a project's settings row starts from."""

    def first(group):
        states = State.objects.filter(project_id=project_id, group=group).order_by("sequence")
        return states.values_list("id", flat=True).first()

    return {
        "branch_linked_state_id": first("started"),
        "ready_for_review_state_id": None,
        "changes_requested_state_id": first("unstarted"),
        "approved_state_id": None,
        "merged_state_id": first("completed"),
    }


def workspace_user_for_github_id(workspace_id, github_id):
    """The active Plane user linked to this GitHub account (numeric id) who is
    an active member of the workspace, else None."""
    if not github_id:
        return None
    return (
        Account.objects.filter(
            provider="github",
            provider_account_id=str(github_id),
            user__is_active=True,
            user__member_workspace__workspace_id=workspace_id,
            user__member_workspace__is_active=True,
            user__member_workspace__deleted_at__isnull=True,
        )
        .values_list("user_id", flat=True)
        .first()
    )


def resolve_actor(issue, github_user_ids, branch_link=None):
    """D7: the first GitHub user (by numeric id) whose linked Plane account is
    an active member of the item's workspace, else the branch link's creator,
    else the item's creator, else (never null) the workspace owner."""
    for github_id in github_user_ids:
        user_id = workspace_user_for_github_id(issue.workspace_id, github_id)
        if user_id:
            return user_id
    linker_id = branch_link.created_by_id if branch_link else None
    return auto_state_actor_id(issue, linker_id) or issue.created_by_id or issue.workspace.owner_id


def branch_link_for(issue_id, repo, head_ref):
    if not head_ref:
        return None
    return IssueGitLink.objects.filter(issue_id=issue_id, github_repo=repo, kind="branch", ref=head_ref).first()


def lock_live_item(issue_id):
    """The row-locked item, or None unless it is a live work item: not
    deleted, archived (case 28), a draft, in triage (intake not accepted) or
    in an archived project -- Plane's `Issue.issue_objects`."""
    try:
        issue = lock_issue_for_transition(issue_id)
    except Issue.DoesNotExist:
        return None
    return issue if Issue.issue_objects.filter(pk=issue.pk).exists() else None


def move(issue, event, settings, context, actor_id, transition_at, github_pr=None):
    """Decide on the locked item's current state and apply it: state, auto
    worklog, and Plane's state activity once the transaction commits."""
    current = _state_info(issue.state, issue.project_id) if issue.state_id else None
    transition = decide_transition(current, event, settings, context)
    if transition is None:
        return None
    if transition.state.missing:
        # Case 9: forget the target and say so once on the item.
        GithubStateAutomation.objects.filter(
            project_id=issue.project_id, **{f"{transition.rule}_state_id": transition.state.id}
        ).update(**{f"{transition.rule}_state": None, "updated_at": timezone.now()})
        IssueActivity.objects.create(
            issue_id=issue.id,
            project_id=issue.project_id,
            workspace_id=issue.workspace_id,
            actor_id=actor_id,
            verb="updated",
            field="github",
            comment=SKIPPED_NOTE,
            epoch=int(timezone.now().timestamp()),
        )
        return None

    old_state_id = issue.state_id
    issue.state_id = transition.state.id
    issue.save(update_fields=["state", "updated_at"])
    sync_auto_state_worklog(
        issue=issue,
        user_id=actor_id,
        old_state_id=old_state_id,
        new_state_id=issue.state_id,
        transition_at=transition_at,
    )
    requested = {"state_id": str(issue.state_id)}
    if github_pr:
        # track_state then says "updated the state via GitHub PR #N to".
        requested["github_pr"] = github_pr
    transaction.on_commit(
        partial(
            issue_activity.delay,
            type="issue.activity.updated",
            requested_data=json.dumps(requested),
            current_instance=json.dumps({"state_id": str(old_state_id)}),
            actor_id=str(actor_id),
            issue_id=str(issue.id),
            project_id=str(issue.project_id),
            epoch=int(transition_at.timestamp()),
            notification=True,
        )
    )
    return transition


def create_github_comment(issue, actor_id, external_id, comment_html):
    """A Plane comment from GitHub, deduplicated per item on `external_id`
    (call with the item locked), with the usual comment activity."""
    if IssueComment.objects.filter(issue_id=issue.id, external_source="github", external_id=external_id).exists():
        return None
    comment = IssueComment(
        issue_id=issue.id,
        project_id=issue.project_id,
        workspace_id=issue.workspace_id,
        actor_id=actor_id,
        comment_html=comment_html,
        external_source="github",
        external_id=external_id,
    )
    comment.save(created_by_id=actor_id)
    transaction.on_commit(
        partial(
            issue_activity.delay,
            type="comment.activity.created",
            requested_data=json.dumps({"id": str(comment.id), "comment_html": comment.comment_html}),
            actor_id=str(actor_id),
            issue_id=str(issue.id),
            project_id=str(issue.project_id),
            current_instance=None,
            epoch=int(timezone.now().timestamp()),
            notification=True,
        )
    )
    return comment


def https_link(url, text):
    """`text` (already escaped) linked to `url` only if it is an https URL."""
    if isinstance(url, str) and url.startswith("https://"):
        return f'<a href="{escape(url)}">{text}</a>'
    return text


def _merge_comment(issue, actor_id, repo, pr, base_ref):
    # D8: count this item's live PR links; closed-unmerged ones don't count.
    links = IssueGitLink.objects.filter(issue_id=issue.id, kind="pr", state__in=("open", "merged"))
    total = links.count()
    merged = links.filter(state="merged").count()
    pr_link = https_link(pr.get("html_url"), f"PR #{int(pr['number'])}")
    text = f"{pr_link} merged into <code>{escape(base_ref)}</code>"
    merged_by = (pr.get("merged_by") or {}).get("login")
    if merged_by:
        text += f" by {escape(str(merged_by))}"
    if total > 1:
        text += f" ({merged} of {total})"
    create_github_comment(issue, actor_id, f"pr-merged:{repo}#{pr['number']}", f"<p>{text}</p>")


def automate_pull_request(payload, links):
    """Run the rules for a `pull_request` delivery on every PR link it just
    updated (one per item). Items are locked in issue-id order."""
    action = payload.get("action")
    repo_payload = payload.get("repository") or {}
    repo = repo_payload.get("full_name")
    pr = payload.get("pull_request") or {}
    merged = action == "closed" and bool(pr.get("merged"))
    base_ref = (pr.get("base") or {}).get("ref") or ""
    head_ref = (pr.get("head") or {}).get("ref") or ""
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    merged_at = parse_datetime(pr.get("merged_at") or "") if merged else None
    github_pr = {"repo": repo, "number": pr.get("number")}

    for link in sorted(links, key=lambda link: link.issue_id):
        if action == "reopened" and link.moved_back_by_close:
            IssueGitLink.objects.filter(pk=link.pk).update(moved_back_by_close=False)
        settings = load_settings(link.project_id)
        if not settings.enabled:
            continue
        issue = lock_live_item(link.issue_id)
        if issue is None:
            continue
        # Case 31: a merge ends the running auto session when it merged. A
        # session started at or after merged_at (a late delivery) cannot end
        # then -- it would be skipped and keep running -- so it ends now.
        transition_at = merged_at or timezone.now()
        session = active_auto_state_worklog(issue.id) if merged_at else None
        if session and session.started_at >= merged_at:
            transition_at = timezone.now()
        actor_id = resolve_actor(issue, [(pr.get("user") or {}).get("id")], branch_link_for(issue.id, repo, head_ref))
        context = EventContext(
            is_draft=bool(pr.get("draft")),
            merged=merged,
            base_ref=base_ref,
            default_branch=repo_payload.get("default_branch") or "",
            other_open_prs=(
                IssueGitLink.objects.filter(issue_id=issue.id, kind="pr", state="open").exclude(pk=link.pk).count()
                if merged
                else 0
            ),
            detected_via=link.detected_via,
            closes_item=names_item(text, link.project.identifier, issue.sequence_id),
            moved_back_by_close=link.moved_back_by_close,
        )
        transition = move(issue, action, settings, context, actor_id, transition_at, github_pr)
        if transition and action == "closed" and not merged:
            IssueGitLink.objects.filter(pk=link.pk).update(moved_back_by_close=True)
        if merged:
            _merge_comment(issue, actor_id, repo, pr, base_ref)


def automate_branch_link(issue_id, actor_id):
    """A branch was created or linked from Plane by `actor_id`."""
    with transaction.atomic():
        issue = lock_live_item(issue_id)
        if issue is None:
            return
        settings = load_settings(issue.project_id)
        if settings.enabled:
            move(issue, "branch_linked", settings, EventContext(), actor_id, timezone.now())


def automate_review(payload, links):
    """Run the rules for a submitted review on every live link of its PR
    (locked, issue-id order). Changes requested also copies the review to
    each linked item of an automated project, after commit (D10). A review
    counts for an item when its author is a TRUSTED_REVIEWER, the repository
    is private, or the reviewer's GitHub account is linked to an active member
    of the item's workspace; otherwise it does nothing for that item."""
    review = payload.get("review") or {}
    reviewer = review.get("user") or {}
    trusted = review.get("author_association") in TRUSTED_REVIEWERS or payload["repository"].get("private")
    state = str(review.get("state") or "").lower()
    submitted_at = parse_datetime(review.get("submitted_at") or "")
    repo = payload["repository"]["full_name"]
    pr = payload["pull_request"]
    head_ref = (pr.get("head") or {}).get("ref") or ""
    author_github_id = (pr.get("user") or {}).get("id")
    github_pr = {"repo": repo, "number": pr["number"]}

    copy_to = []
    for link in links:
        if not trusted and not workspace_user_for_github_id(link.workspace_id, reviewer.get("id")):
            continue
        last = link.last_review_submitted_at
        # Case 24: only a newer approve/changes-requested review decides;
        # comment-only reviews never block an earlier decision.
        newer = last is None or (submitted_at is not None and submitted_at > last)
        if state in ("approved", "changes_requested") and submitted_at and newer:
            IssueGitLink.objects.filter(pk=link.pk).update(last_review_submitted_at=submitted_at)
        settings = load_settings(link.project_id)
        if not settings.enabled:
            continue
        issue = lock_live_item(link.issue_id)
        if issue is None:
            continue
        actor_id = resolve_actor(issue, [author_github_id], branch_link_for(issue.id, repo, head_ref))
        context = EventContext(latest_review=newer)
        move(issue, f"review_{state}", settings, context, actor_id, timezone.now(), github_pr)
        if state == "changes_requested":
            copy_to.append(str(issue.id))

    if copy_to and review.get("id"):
        # Imported here: the task module imports this one.
        from plane.bgtasks.github_review_task import copy_github_review_to_issues

        transaction.on_commit(
            partial(
                copy_github_review_to_issues.delay,
                installation_id=payload["installation"]["id"],
                repo=repo,
                pr_number=pr["number"],
                review_id=review.get("id"),
                review_url=review.get("html_url"),
                review_body=review.get("body") or "",
                reviewer_login=reviewer.get("login") or "",
                reviewer_github_id=reviewer.get("id"),
                pr_author_github_id=author_github_id,
                head_ref=head_ref,
                issue_ids=copy_to,
            )
        )

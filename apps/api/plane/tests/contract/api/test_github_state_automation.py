# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Contract tests for GitHub PR -> work-item state automation.

POST       /api/github/webhook/ (pull_request, pull_request_review)
POST       /api/workspaces/<slug>/projects/<project_id>/issues/<issue_id>/github/create-branch/
GET/PATCH  /api/workspaces/<slug>/projects/<project_id>/github/state-automation/
Celery     plane.bgtasks.github_review_task.copy_github_review_to_issues

"case N" refers to §4 of the product plan (github-pr-state-sync-plan.md);
the pure rule table is unit-tested in
plane/tests/unit/services/test_github_state_automation_engine.py.
Case 32 (manifest subscribes to pull_request_review) is asserted in
test_github_setup_flow.py; case 33 (staging uses its own GitHub App) is a
deploy note in docs/github-integration/state-automation.md.
"""

import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from plane.db.models import (
    Account,
    Issue,
    IssueActivity,
    IssueComment,
    Project,
    ProjectMember,
    State,
    User,
    WorkItemWorklog,
    Workspace,
    WorkspaceMember,
)
from plane.db.models.integration.github_app import GithubAppInstallation, GithubEnabledRepository
from plane.db.models.integration.github_sync import (
    GithubStateAutomation,
    GithubWebhookDelivery,
    IssueGitLink,
    RepoProjectMapping,
)
from plane.db.models.state import StateGroup
from plane.tests.contract.api.test_github_sync import (
    _configure_webhook_app,
    _create_branch_url,
    _post_signed_webhook_event,
)

REPO = "acme/widgets"
AUTHOR_GITHUB_ID = 4242
_clock = itertools.count()


def _tick():
    """A strictly newer GitHub `updated_at` on every call."""
    return (datetime(2026, 11, 30, 8, 0, tzinfo=dt_timezone.utc) + timedelta(seconds=next(_clock))).isoformat()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def activity_delay():
    """Every Celery task this feature enqueues, captured instead of sent."""
    with patch("plane.bgtasks.issue_activities_task.issue_activity.delay") as delay:
        yield delay


@pytest.fixture(autouse=True)
def review_copy_delay():
    with patch("plane.bgtasks.github_review_task.copy_github_review_to_issues.delay") as delay:
        yield delay


def _make_states(project):
    rows = [
        ("Backlog", StateGroup.BACKLOG, 15000),
        ("Todo", StateGroup.UNSTARTED, 25000),
        ("In Progress", StateGroup.STARTED, 35000),
        ("In Review", StateGroup.STARTED, 36000),
        ("Testing", StateGroup.STARTED, 37000),
        ("Done", StateGroup.COMPLETED, 45000),
        ("Cancelled", StateGroup.CANCELLED, 55000),
    ]
    states = {}
    for name, group, sequence in rows:
        states[name] = State.objects.create(
            name=name,
            color="#000000",
            sequence=sequence,
            group=group.value,
            project=project,
            workspace=project.workspace,
            default=name == "Todo",
        )
    states["Triage"] = State.triage_objects.create(
        name="Triage", color="#000000", group=StateGroup.TRIAGE.value, project=project, workspace=project.workspace
    )
    return states


def _make_project(workspace, user, name, identifier):
    project = Project.objects.create(name=name, identifier=identifier, workspace=workspace, created_by=user)
    ProjectMember.objects.create(workspace=workspace, project=project, member=user, role=20, is_active=True)
    return project


@pytest.fixture
def project(db, workspace, create_user):
    return _make_project(workspace, create_user, "Test Project", "TP")


@pytest.fixture
def states(project):
    return _make_states(project)


def _make_issue(project, state, user, name="Item"):
    # BaseModel.save() clears created_by when there is no request user.
    issue = Issue(name=name, project=project, workspace=project.workspace, state=state)
    issue.save(created_by_id=user.id)
    return issue


@pytest.fixture
def issue(project, states, create_user):
    return _make_issue(project, states["Todo"], create_user)


def _map_repo(project, repository):
    return RepoProjectMapping.objects.create(
        workspace=project.workspace,
        project=project,
        repository=repository,
        github_installation_id=repository.installation.installation_id,
        github_repo=repository.full_name,
        is_default=not RepoProjectMapping.objects.filter(project=project, is_default=True).exists(),
    )


@pytest.fixture
def github(db, workspace, project):
    installation = GithubAppInstallation.objects.create(
        workspace=workspace, installation_id=92001, account_login="acme"
    )
    repository = GithubEnabledRepository.objects.create(
        installation=installation,
        github_repository_id=93001,
        full_name=REPO,
        default_branch="main",
        is_enabled=True,
    )
    mapping = _map_repo(project, repository)
    return SimpleNamespace(
        installation=installation, repository=repository, mapping=mapping, secret=_configure_webhook_app()
    )


def _enable(project, states, **overrides):
    values = {
        "enabled": True,
        "branch_linked_state": states["In Progress"],
        "ready_for_review_state": states["In Review"],
        "changes_requested_state": states["Todo"],
        "merged_state": states["Done"],
        **overrides,
    }
    return GithubStateAutomation.objects.create(project=project, **values)


@pytest.fixture
def automation(project, states):
    return _enable(project, states)


def _link_branch(issue, ref="feature/tp-1", user=None, repo=REPO):
    link = IssueGitLink(
        workspace=issue.workspace,
        project=issue.project,
        issue=issue,
        github_repo=repo,
        kind="branch",
        ref=ref,
        url=f"https://github.com/{repo}/tree/{ref}",
        state="open",
        detected_via="manual",
    )
    link.save(created_by_id=(user or issue.created_by).id)
    return link


def _pr_payload(
    github,
    action="opened",
    number=17,
    head="feature/tp-1",
    title="Work",
    body="",
    draft=False,
    merged=False,
    base="main",
    merged_at=None,
    author_id=AUTHOR_GITHUB_ID,
    updated_at=None,
    repository=None,
):
    repository = repository or github.repository
    return {
        "action": action,
        "installation": {"id": github.installation.installation_id},
        "repository": {
            "id": repository.github_repository_id,
            "full_name": repository.full_name,
            "default_branch": "main",
        },
        "pull_request": {
            "number": number,
            "title": title,
            "body": body,
            "draft": draft,
            "head": {"ref": head},
            "base": {"ref": base},
            "html_url": f"https://github.com/{repository.full_name}/pull/{number}",
            "merged": merged,
            "merged_at": merged_at,
            "merged_by": {"login": "octo-merger"} if merged else None,
            "user": {"id": author_id, "login": "octo-author"},
            "updated_at": updated_at or _tick(),
        },
    }


def _send(api_client, github, payload, event="pull_request", delivery_id=None):
    response = _post_signed_webhook_event(api_client, payload, github.secret, delivery_id or str(uuid.uuid4()), event)
    assert response.status_code == 200, response.content
    return response


def _deliver(api_client, github, django_capture_on_commit_callbacks, **kwargs):
    """POST one pull_request delivery and run its on_commit callbacks."""
    event = kwargs.pop("event", "pull_request")
    delivery_id = kwargs.pop("delivery_id", None)
    payload = kwargs.pop("payload", None) or _pr_payload(github, **kwargs)
    with django_capture_on_commit_callbacks(execute=True):
        _send(api_client, github, payload, event=event, delivery_id=delivery_id)
    return payload


def _state_of(issue):
    issue.refresh_from_db()
    return issue.state.name


def _merged(at="2026-11-30T09:00:00Z", **kwargs):
    return {"action": "closed", "merged": True, "merged_at": at, **kwargs}


def _state_calls(delay):
    return [call.kwargs for call in delay.call_args_list if call.kwargs["type"] == "issue.activity.updated"]


def _comment_calls(delay):
    return [call.kwargs for call in delay.call_args_list if call.kwargs["type"] == "comment.activity.created"]


def _comments(issue):
    return list(IssueComment.objects.filter(issue=issue, external_source="github").order_by("created_at"))


# ---------------------------------------------------------------------------
# PR lifecycle (cases 17-23) and the activity shape
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPullRequestLifecycle:
    @pytest.mark.django_db
    def test_case_17_draft_links_only_then_ready_moves_to_review(
        self, api_client, github, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        issue.state = automation.branch_linked_state
        issue.save(update_fields=["state"])

        _deliver(api_client, github, django_capture_on_commit_callbacks, draft=True)
        assert IssueGitLink.objects.filter(issue=issue, kind="pr", pr_number=17).exists()
        assert _state_of(issue) == "In Progress"
        assert _state_calls(activity_delay) == []

        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        assert _state_of(issue) == "In Review"

        (call,) = _state_calls(activity_delay)
        assert json.loads(call["requested_data"]) == {
            "state_id": str(automation.ready_for_review_state_id),
            "github_pr": {"repo": REPO, "number": 17},
        }
        assert json.loads(call["current_instance"]) == {"state_id": str(automation.branch_linked_state_id)}
        assert call["issue_id"] == str(issue.id) and call["notification"] is True

    @pytest.mark.django_db
    def test_state_activity_says_via_github_pr_and_the_extra_key_adds_nothing(self, issue, states):
        from plane.bgtasks.issue_activities_task import issue_activity

        issue_activity(
            type="issue.activity.updated",
            requested_data=json.dumps(
                {"state_id": str(states["In Review"].id), "github_pr": {"repo": REPO, "number": 17}}
            ),
            current_instance=json.dumps({"state_id": str(states["Todo"].id)}),
            issue_id=str(issue.id),
            actor_id=str(issue.created_by_id),
            project_id=str(issue.project_id),
            epoch=int(timezone.now().timestamp()),
        )
        (activity,) = IssueActivity.objects.filter(issue=issue)
        assert (activity.field, activity.old_value, activity.new_value) == ("state", "Todo", "In Review")
        assert activity.comment == "updated the state via GitHub PR #17 to"

    @pytest.mark.django_db
    def test_case_17_synchronize_edited_and_labeled_change_nothing(
        self, api_client, github, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        issue.state = automation.branch_linked_state
        issue.save(update_fields=["state"])
        for action in ("synchronize", "edited", "labeled"):
            _deliver(api_client, github, django_capture_on_commit_callbacks, action=action)
        assert _state_of(issue) == "In Progress"
        assert _state_calls(activity_delay) == []

    @pytest.mark.django_db
    def test_case_18_back_to_draft_returns_to_started_only_from_review(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "In Review"
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="converted_to_draft")
        assert _state_of(issue) == "In Progress"

        issue.state = states["Testing"]
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="converted_to_draft")
        assert _state_of(issue) == "Testing"

    @pytest.mark.django_db
    def test_case_19_closed_unmerged_then_reopened_returns_to_review(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="closed")
        assert _state_of(issue) == "In Progress"
        link = IssueGitLink.objects.get(issue=issue, kind="pr")
        assert link.state == "closed" and link.moved_back_by_close is True

        _deliver(api_client, github, django_capture_on_commit_callbacks, action="reopened")
        assert _state_of(issue) == "In Review"
        link.refresh_from_db()
        assert link.state == "open" and link.moved_back_by_close is False

    @pytest.mark.django_db
    def test_case_19_reopen_without_the_close_rule_does_not_move(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        # Closed while In Progress (not the review state): nothing moved it,
        # so a reopen must not push it to review either.
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, draft=True)
        issue.state = automation.branch_linked_state
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="closed")
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="reopened")
        assert _state_of(issue) == "In Progress"

    @pytest.mark.django_db
    def test_merge_into_default_branch_moves_to_done_with_one_merge_comment(
        self, api_client, github, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Done"
        (comment,) = _comments(issue)
        assert comment.external_id == f"pr-merged:{REPO}#17"
        assert "PR #17</a> merged into <code>main</code> by octo-merger" in comment.comment_html
        assert [json.loads(c["requested_data"])["id"] for c in _comment_calls(activity_delay)] == [str(comment.id)]

    @pytest.mark.django_db
    def test_case_20_merge_into_another_branch_comments_only(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged(base="staging"))
        assert _state_of(issue) == "In Review"
        (comment,) = _comments(issue)
        assert "merged into <code>staging</code>" in comment.comment_html

    @pytest.mark.django_db
    def test_target_branch_setting_replaces_the_default_branch(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        automation.target_branch = "release"
        automation.save(update_fields=["target_branch"])
        _link_branch(issue)
        _link_branch(issue, ref="feature/tp-1-rc")
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Todo"
        _deliver(
            api_client, github, django_capture_on_commit_callbacks,
            number=18, head="feature/tp-1-rc", **_merged(base="release"),
        )  # fmt: skip
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_case_21_merged_revert_pr_only_comments(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        automation.merge_rule = "closes_only"
        automation.save(update_fields=["merge_rule"])
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, body="Closes TP-1", **_merged())
        assert _state_of(issue) == "Done"
        # The change is being reverted, so a human puts the item back to work.
        issue.state = states["In Progress"]
        issue.save(update_fields=["state"])
        # GitHub's revert PR: its own branch, the original title (a title
        # match) and a "Reverts" body with no Closes keyword: comment only.
        _deliver(
            api_client, github, django_capture_on_commit_callbacks,
            number=18, head="revert-17-feature/tp-1", title='Revert "TP-1 work"', body=f"Reverts {REPO}#17",
            **_merged(),
        )  # fmt: skip
        assert IssueGitLink.objects.get(issue=issue, kind="pr", pr_number=18).state == "merged"
        assert _state_of(issue) == "In Progress"
        assert [c.external_id for c in _comments(issue)] == [f"pr-merged:{REPO}#17", f"pr-merged:{REPO}#18"]

    @pytest.mark.django_db
    def test_case_22_branch_deleted_after_merge_is_ignored(
        self, api_client, github, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Done"
        activity_delay.reset_mock()
        # GitHub deletes the merged branch and sends a `delete` event.
        payload = {
            "ref": "feature/tp-1",
            "ref_type": "branch",
            "installation": {"id": github.installation.installation_id},
            "repository": {"id": github.repository.github_repository_id, "full_name": REPO},
        }
        _deliver(api_client, github, django_capture_on_commit_callbacks, event="delete", payload=payload)
        assert _state_of(issue) == "Done"
        assert len(_comments(issue)) == 1
        activity_delay.assert_not_called()
        assert IssueGitLink.objects.filter(issue=issue, kind="branch").exists()
        assert IssueGitLink.objects.get(issue=issue, kind="pr").state == "merged"

    @pytest.mark.django_db
    def test_case_23_bot_pr_only_acts_on_items_it_links(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        bot = {"author_id": 49699333, "head": "dependabot/npm/lodash-4.17.21", "title": "Bump lodash"}
        _deliver(api_client, github, django_capture_on_commit_callbacks, **bot)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **bot, **_merged())
        assert _state_of(issue) == "Todo"
        assert not IssueGitLink.objects.filter(kind="pr").exists()

        _link_branch(issue, ref="dependabot/npm/lodash-4.17.21")
        _deliver(api_client, github, django_capture_on_commit_callbacks, number=18, **bot)
        assert _state_of(issue) == "In Review"


# ---------------------------------------------------------------------------
# Delivery / ordering (cases 1-4)
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestDeliveryAndOrdering:
    @pytest.mark.django_db
    def test_case_1_redelivery_does_not_transition_or_comment_twice(
        self, api_client, github, issue, states, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        payload = _pr_payload(github, **_merged())
        _deliver(api_client, github, django_capture_on_commit_callbacks, payload=payload, delivery_id="d-merge")
        assert _state_of(issue) == "Done"
        # A human reopens it; GitHub's retry of the same delivery must not undo that.
        issue.state = states["Todo"]
        issue.save(update_fields=["state"])
        activity_delay.reset_mock()

        _deliver(api_client, github, django_capture_on_commit_callbacks, payload=payload, delivery_id="d-merge")
        assert _state_of(issue) == "Todo"
        assert len(_comments(issue)) == 1
        activity_delay.assert_not_called()
        assert GithubWebhookDelivery.objects.filter(delivery_id="d-merge").count() == 1

    @pytest.mark.django_db
    def test_case_2_late_ready_for_review_cannot_pull_a_done_item_back(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        early = _tick()
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Done"
        # Stale timestamp: the link update is refused, so no automation runs.
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review", updated_at=early)
        # Newer timestamp: still never moves a completed item.
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_events_of_one_action_share_a_timestamp_and_each_still_runs_the_rules(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        # GitHub sends e.g. labeled + ready_for_review for one action with the
        # same updated_at, in any order: the noise event must not swallow the
        # transition.
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, draft=True)
        same = _tick()
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="labeled", updated_at=same)
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review", updated_at=same)
        assert _state_of(issue) == "In Review"
        assert IssueGitLink.objects.get(issue=issue, kind="pr").github_updated_at == datetime.fromisoformat(same)

    @pytest.mark.django_db
    def test_case_3_transition_locks_the_item_and_decides_on_the_locked_state(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        from plane.services.github import state_automation

        _link_branch(issue)
        real_lock = state_automation.lock_issue_for_transition
        locked = []

        def concurrent_human_wins(issue_id):
            # Another request cancelled the item while this delivery waited
            # for the row lock; the decision must use what the lock returns.
            Issue.objects.filter(pk=issue_id).update(state=states["Cancelled"])
            locked.append(issue_id)
            return real_lock(issue_id)

        with patch.object(state_automation, "lock_issue_for_transition", side_effect=concurrent_human_wins):
            _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert locked == [issue.id]
        assert _state_of(issue) == "Cancelled"

    @pytest.mark.django_db
    def test_case_4_processing_error_rolls_back_delivery_state_and_activity(
        self, api_client, github, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        api_client.raise_request_exception = False
        with (
            patch("plane.services.github.state_automation.sync_auto_state_worklog", side_effect=RuntimeError("boom")),
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = _post_signed_webhook_event(
                api_client, _pr_payload(github), github.secret, "d-error", "pull_request"
            )
        assert response.status_code == 500
        assert not GithubWebhookDelivery.objects.filter(delivery_id="d-error").exists()
        assert not IssueGitLink.objects.filter(kind="pr").exists()
        assert _state_of(issue) == "Todo"
        assert callbacks == []
        activity_delay.assert_not_called()


# ---------------------------------------------------------------------------
# Humans vs automation (cases 5-9)
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestHumansWin:
    @pytest.mark.django_db
    def test_case_5_item_moved_to_testing_by_hand_stays_there(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        issue.state = states["Testing"]
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        assert _state_of(issue) == "Testing"

    @pytest.mark.django_db
    def test_case_6_cancelled_item_is_never_changed(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        issue.state = states["Cancelled"]
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Cancelled"

    @pytest.mark.django_db
    def test_case_7_item_reopened_from_done_moves_again(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        issue.state = states["Done"]
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "Done"
        issue.state = states["Todo"]
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        assert _state_of(issue) == "In Review"

    @pytest.mark.django_db
    @pytest.mark.parametrize("row", ["none", "disabled"])
    def test_case_8_automation_off_updates_links_only(
        self, api_client, github, issue, project, states, row, activity_delay, django_capture_on_commit_callbacks
    ):
        if row == "disabled":
            _enable(project, states, enabled=False)
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert IssueGitLink.objects.get(issue=issue, kind="pr").state == "merged"
        assert _state_of(issue) == "Todo"
        assert _comments(issue) == []
        activity_delay.assert_not_called()

    @pytest.mark.django_db
    def test_case_9_deleted_target_state_clears_the_setting_and_notes_it(
        self, api_client, github, issue, states, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        State.all_state_objects.filter(pk=states["In Review"].pk).update(deleted_at=timezone.now())
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "Todo"
        automation.refresh_from_db()
        assert automation.ready_for_review_state_id is None
        assert automation.merged_state_id == states["Done"].id
        (note,) = IssueActivity.objects.filter(issue=issue, field="github")
        assert note.comment == "GitHub automation skipped: the target state was deleted"
        assert _state_calls(activity_delay) == []

        # The rule is now "do nothing": no second note.
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        assert IssueActivity.objects.filter(issue=issue, field="github").count() == 1

    @pytest.mark.django_db
    def test_case_9_renamed_target_state_still_works(
        self, api_client, github, issue, states, automation, django_capture_on_commit_callbacks
    ):
        states["In Review"].name = "Code Review"
        states["In Review"].save(update_fields=["name"])
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "Code Review"


# ---------------------------------------------------------------------------
# Linking shapes (cases 10-16)
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestLinkingShapes:
    @pytest.mark.django_db
    def test_case_10_shared_branch_moves_every_item_from_its_own_state(
        self, api_client, github, project, states, create_user, automation, django_capture_on_commit_callbacks
    ):
        todo = _make_issue(project, states["Todo"], create_user, "todo")
        testing = _make_issue(project, states["Testing"], create_user, "testing")
        done = _make_issue(project, states["Done"], create_user, "done")
        for item in (todo, testing, done):
            _link_branch(item, ref="feature/shared")
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="feature/shared")
        assert (_state_of(todo), _state_of(testing), _state_of(done)) == ("In Review", "Testing", "Done")

    @pytest.mark.django_db
    def test_case_11_item_is_done_only_after_its_last_pr_merges(
        self, api_client, github, workspace, issue, automation, django_capture_on_commit_callbacks
    ):
        frontend = GithubEnabledRepository.objects.create(
            installation=github.installation, github_repository_id=93002, full_name="acme/frontend", is_enabled=True
        )
        _map_repo(issue.project, frontend)
        _link_branch(issue)
        _link_branch(issue, repo="acme/frontend")
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        _deliver(api_client, github, django_capture_on_commit_callbacks, number=5, repository=frontend)

        _deliver(api_client, github, django_capture_on_commit_callbacks, number=5, repository=frontend, **_merged())
        assert _state_of(issue) == "In Review"
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Done"
        first, last = _comments(issue)
        assert "PR #5</a> merged into <code>main</code> by octo-merger (1 of 2)" in first.comment_html
        assert "PR #17</a> merged into <code>main</code> by octo-merger (2 of 2)" in last.comment_html

    @pytest.mark.django_db
    def test_case_12_title_only_match_moves_for_review_but_needs_closes_for_done(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="no-key", title="TP-1 work")
        assert IssueGitLink.objects.get(issue=issue, kind="pr").detected_via == "title"
        assert _state_of(issue) == "In Review"
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="no-key", title="TP-1 work", **_merged())
        assert _state_of(issue) == "In Review"
        assert len(_comments(issue)) == 1

        _deliver(
            api_client, github, django_capture_on_commit_callbacks,
            number=18, head="no-key-2", title="TP-1 follow-up", body="Fixes: tp-1", **_merged(),
        )  # fmt: skip
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_title_match_becomes_a_branch_match_once_the_branch_is_linked(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="feature/x", title="TP-1 work")
        link = IssueGitLink.objects.get(issue=issue, kind="pr")
        assert link.detected_via == "title"
        # The user links the PR's branch from Plane: all_linked now merges it
        # to Done without a Closes keyword.
        _link_branch(issue, ref="feature/x")
        _deliver(
            api_client, github, django_capture_on_commit_callbacks, head="feature/x", title="TP-1 work", **_merged()
        )
        link.refresh_from_db()
        assert link.detected_via == "branch"
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_closes_only_merge_rule_skips_branch_linked_items_not_named(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        automation.merge_rule = "closes_only"
        automation.save(update_fields=["merge_rule"])
        _link_branch(issue)
        _link_branch(issue, ref="feature/tp-1-b")
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert _state_of(issue) == "Todo"
        _deliver(
            api_client, github, django_capture_on_commit_callbacks,
            number=18, head="feature/tp-1-b", body="Closes TP-1", **_merged(),
        )  # fmt: skip
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_case_13_ambiguous_key_across_projects_is_a_noop(
        self, api_client, github, workspace, issue, create_user, automation, django_capture_on_commit_callbacks
    ):
        other = _make_project(workspace, create_user, "Other", "OT")
        other_states = _make_states(other)
        _enable(other, other_states)
        other_issue = _make_issue(other, other_states["Todo"], create_user)
        _map_repo(other, github.repository)
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="no-key", title="TP-1 and OT-1")
        assert not IssueGitLink.objects.filter(kind="pr").exists()
        assert (_state_of(issue), _state_of(other_issue)) == ("Todo", "Todo")

    @pytest.mark.django_db
    def test_case_14_closes_naming_an_unmapped_or_foreign_item_is_ignored(
        self, api_client, github, workspace, issue, create_user, automation, django_capture_on_commit_callbacks
    ):
        unmapped = _make_project(workspace, create_user, "Unmapped", "UN")
        unmapped_states = _make_states(unmapped)
        _enable(unmapped, unmapped_states)
        unmapped_issue = _make_issue(unmapped, unmapped_states["Todo"], create_user)
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, body="Closes UN-1", **_merged())
        assert _state_of(unmapped_issue) == "Todo"
        assert not IssueGitLink.objects.filter(issue=unmapped_issue).exists()
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_case_14_closes_naming_a_same_key_item_in_another_workspace_is_ignored(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        owner = User.objects.create(email="foreign@example.com", username="foreign")
        foreign_workspace = Workspace.objects.create(name="Foreign", owner=owner, slug="foreign-workspace")
        foreign_project = _make_project(foreign_workspace, owner, "Foreign", "TP")
        foreign_states = _make_states(foreign_project)
        _enable(foreign_project, foreign_states)
        # TP-1 and TP-2 of the other workspace; this workspace has only TP-1.
        foreign = [_make_issue(foreign_project, foreign_states["Todo"], owner, name) for name in ("one", "two")]
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks, body="Closes TP-2", **_merged())
        _deliver(
            api_client, github, django_capture_on_commit_callbacks,
            number=18, head="no-key", title="TP-2 work", body="Closes TP-2", **_merged(),
        )  # fmt: skip
        assert [_state_of(item) for item in foreign] == ["Todo", "Todo"]
        assert not IssueGitLink.all_objects.filter(issue__in=foreign).exists()
        assert not IssueComment.all_objects.filter(workspace=foreign_workspace).exists()
        assert _state_of(issue) == "Done"

    @pytest.mark.django_db
    def test_case_15_closes_is_read_from_title_and_body_only(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        # v1 never reads commit messages (they are not in the pull_request
        # payload); a title-only item whose PR text has no keyword stays put.
        # Nothing reads `commits` today, so this cannot fail yet: it pins the
        # documented out-of-scope rule (state-automation.md) for whoever adds
        # commit parsing later.
        payload = _pr_payload(github, head="no-key", title="TP-1 work", **_merged())
        payload["pull_request"]["head"]["label"] = "acme:closes-TP-1"
        payload["commits"] = [{"message": "Closes TP-1"}]
        _deliver(api_client, github, django_capture_on_commit_callbacks, payload=payload)
        assert _state_of(issue) == "Todo"

    @pytest.mark.django_db
    def test_case_16_one_repo_two_projects_each_item_uses_its_own_settings(
        self, api_client, github, workspace, issue, create_user, automation, django_capture_on_commit_callbacks
    ):
        other = _make_project(workspace, create_user, "Other", "OT")
        other_states = _make_states(other)
        _enable(other, other_states, ready_for_review_state=other_states["Testing"])
        other_issue = _make_issue(other, other_states["Todo"], create_user)
        _map_repo(other, github.repository)
        _link_branch(issue, ref="feature/shared")
        _link_branch(other_issue, ref="feature/shared")
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="feature/shared")
        assert (_state_of(issue), _state_of(other_issue)) == ("In Review", "Testing")


# ---------------------------------------------------------------------------
# Plane structure (27-29) and time tracking / attribution (30-31)
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestPlaneStructureAndAttribution:
    @pytest.mark.django_db
    def test_case_27_parent_moves_alone_and_never_cascades(
        self, api_client, github, project, issue, states, create_user, automation, django_capture_on_commit_callbacks
    ):
        child = _make_issue(project, states["Todo"], create_user, "child")
        child.parent = issue
        child.save(update_fields=["parent"])
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert (_state_of(issue), _state_of(child)) == ("In Review", "Todo")

        _link_branch(child, ref="feature/child")
        _deliver(api_client, github, django_capture_on_commit_callbacks, number=18, head="feature/child", **_merged())
        assert (_state_of(issue), _state_of(child)) == ("In Review", "Done")

    @pytest.mark.django_db
    def test_case_28_archived_and_deleted_items_are_skipped(
        self, api_client, github, project, issue, states, create_user, automation, django_capture_on_commit_callbacks
    ):
        deleted = _make_issue(project, states["Todo"], create_user, "deleted")
        for item in (issue, deleted):
            _link_branch(item, ref="feature/shared")
        Issue.all_objects.filter(pk=issue.pk).update(archived_at=timezone.now().date())
        Issue.all_objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="feature/shared", **_merged())
        assert Issue.all_objects.get(pk=issue.pk).state.name == "Todo"
        assert Issue.all_objects.get(pk=deleted.pk).state.name == "Todo"
        assert not IssueComment.objects.filter(external_source="github").exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("kind", ["draft", "triage", "archived_project"])
    def test_draft_triage_and_archived_project_items_get_links_but_never_move(
        self, api_client, github, project, issue, states, automation, kind, django_capture_on_commit_callbacks
    ):
        if kind == "draft":
            Issue.all_objects.filter(pk=issue.pk).update(is_draft=True)
        elif kind == "triage":
            # An intake item not accepted yet.
            Issue.all_objects.filter(pk=issue.pk).update(state=states["Triage"])
        else:
            Project.objects.filter(pk=project.pk).update(archived_at=timezone.now())
        before = Issue.all_objects.get(pk=issue.pk).state_id
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        assert IssueGitLink.objects.get(issue_id=issue.pk, kind="pr").state == "merged"
        assert Issue.all_objects.get(pk=issue.pk).state_id == before
        assert not IssueComment.all_objects.filter(issue_id=issue.pk).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("guard", ["suspended", "repo_disabled", "mapping_removed"])
    def test_case_29_inactive_installation_repo_or_mapping_is_a_noop(
        self, api_client, github, issue, automation, guard, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        if guard == "suspended":
            GithubAppInstallation.objects.filter(pk=github.installation.pk).update(is_active=False)
        elif guard == "repo_disabled":
            GithubEnabledRepository.objects.filter(pk=github.repository.pk).update(is_enabled=False)
        else:
            RepoProjectMapping.objects.filter(pk=github.mapping.pk).update(deleted_at=timezone.now())
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "Todo"
        assert not IssueGitLink.objects.filter(kind="pr").exists()

    @pytest.mark.django_db
    def test_case_30_actor_is_the_pr_authors_plane_user(
        self, api_client, github, workspace, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        author = User.objects.create(email="author@example.com", username="author")
        WorkspaceMember.objects.create(workspace=workspace, member=author, role=15)
        Account.objects.create(
            user=author, provider="github", provider_account_id=str(AUTHOR_GITHUB_ID), access_token=""
        )
        _link_branch(issue)
        issue.state = automation.branch_linked_state
        issue.save(update_fields=["state"])
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged())
        (call,) = _state_calls(activity_delay)
        assert call["actor_id"] == str(author.id)
        assert _comments(issue)[0].actor_id == author.id

    @pytest.mark.django_db
    def test_case_30_github_user_outside_the_workspace_falls_back_to_branch_link_creator(
        self, api_client, github, workspace, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        outsider = User.objects.create(email="outsider@example.com", username="outsider")
        Account.objects.create(
            user=outsider, provider="github", provider_account_id=str(AUTHOR_GITHUB_ID), access_token=""
        )
        linker = User.objects.create(email="linker@example.com", username="linker")
        WorkspaceMember.objects.create(workspace=workspace, member=linker, role=15)
        _link_branch(issue, user=linker)
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        (call,) = _state_calls(activity_delay)
        assert call["actor_id"] == str(linker.id)
        # Entering a started state opened the auto session for that user.
        (session,) = WorkItemWorklog.objects.filter(issue=issue, source="auto_state")
        assert session.logged_by_id == linker.id

    @pytest.mark.django_db
    def test_case_30_no_github_user_and_no_branch_link_falls_back_to_the_item_creator(
        self, api_client, github, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="no-key", title="TP-1 work")
        (call,) = _state_calls(activity_delay)
        assert call["actor_id"] == str(issue.created_by_id)

    @pytest.mark.django_db
    @pytest.mark.parametrize("inactive", ["user", "membership"])
    def test_case_30_inactive_github_user_or_membership_falls_back_to_branch_link_creator(
        self, api_client, github, workspace, issue, automation, inactive, activity_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        author = User.objects.create(email="author@example.com", username="author", is_active=inactive != "user")
        WorkspaceMember.objects.create(workspace=workspace, member=author, role=15, is_active=inactive != "membership")
        Account.objects.create(
            user=author, provider="github", provider_account_id=str(AUTHOR_GITHUB_ID), access_token=""
        )
        linker = User.objects.create(email="linker@example.com", username="linker")
        WorkspaceMember.objects.create(workspace=workspace, member=linker, role=15)
        _link_branch(issue, user=linker)
        _deliver(api_client, github, django_capture_on_commit_callbacks, action="ready_for_review")
        (call,) = _state_calls(activity_delay)
        assert call["actor_id"] == str(linker.id)

    @pytest.mark.django_db
    def test_case_30_item_without_a_creator_falls_back_to_the_workspace_owner(
        self, api_client, github, workspace, issue, automation, activity_delay, django_capture_on_commit_callbacks
    ):
        owner = User.objects.create(email="owner@example.com", username="owner")
        Workspace.objects.filter(pk=workspace.pk).update(owner=owner)
        Issue.all_objects.filter(pk=issue.pk).update(created_by=None)
        # Title match: no branch link, and the PR author has no Plane account.
        _deliver(api_client, github, django_capture_on_commit_callbacks, head="no-key", title="TP-1 work")
        assert _state_of(issue) == "In Review"
        (call,) = _state_calls(activity_delay)
        assert uuid.UUID(call["actor_id"]) == owner.id
        (session,) = WorkItemWorklog.objects.filter(issue=issue, source="auto_state", stopped_at__isnull=True)
        assert session.logged_by_id == owner.id

    @pytest.mark.django_db
    def test_case_31_merge_closes_the_auto_session_at_merged_at(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        session = WorkItemWorklog.objects.get(issue=issue, source="auto_state", stopped_at__isnull=True)
        merged_at = session.started_at + timedelta(hours=2)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged(at=merged_at.isoformat()))
        session.refresh_from_db()
        assert session.stopped_at == merged_at

    @pytest.mark.django_db
    def test_case_31_late_merge_delivery_closes_a_session_started_after_merged_at(
        self, api_client, github, issue, automation, django_capture_on_commit_callbacks
    ):
        # The merge happened, a human started the item, then the (late)
        # delivery arrives: merged_at is before the session, so it must end now.
        _link_branch(issue)
        _deliver(api_client, github, django_capture_on_commit_callbacks)
        session = WorkItemWorklog.objects.get(issue=issue, source="auto_state", stopped_at__isnull=True)
        merged_at = session.started_at - timedelta(minutes=5)
        _deliver(api_client, github, django_capture_on_commit_callbacks, **_merged(at=merged_at.isoformat()))
        assert _state_of(issue) == "Done"
        session.refresh_from_db()
        assert session.stopped_at is not None and session.stopped_at > session.started_at


# ---------------------------------------------------------------------------
# Branch create/link endpoint
# ---------------------------------------------------------------------------


@pytest.mark.contract
class TestBranchLinkedRule:
    @pytest.mark.django_db
    def test_creating_a_branch_moves_a_todo_item_as_the_requesting_user(
        self, session_client, github, workspace, project, issue, create_user, automation, activity_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        url = _create_branch_url(workspace.slug, project.id, issue.id)
        created = {"branch_name": "feature/tp-1", "url": f"https://github.com/{REPO}/tree/feature/tp-1", "sha": "c0"}
        with (
            patch("plane.app.views.github_sync.GitHubClient.get_branch_sha", return_value=None),
            patch("plane.app.views.github_sync.GitHubClient.create_branch", return_value=created),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = session_client.post(url, {"branch_name": "feature/tp-1"}, format="json")
        assert response.status_code == 201, response.data
        assert _state_of(issue) == "In Progress"
        (call,) = _state_calls(activity_delay)
        assert call["actor_id"] == str(create_user.id)
        assert json.loads(call["requested_data"]) == {"state_id": str(automation.branch_linked_state_id)}

    @pytest.mark.django_db
    def test_linking_an_existing_branch_moves_backlog_but_not_a_started_item(
        self, session_client, github, workspace, project, issue, states, automation,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        url = _create_branch_url(workspace.slug, project.id, issue.id)
        issue.state = states["Backlog"]
        issue.save(update_fields=["state"])
        with patch("plane.app.views.github_sync.GitHubClient.get_branch_sha", return_value="c0"):
            assert session_client.post(url, {"branch_name": "feature/a"}, format="json").status_code == 200
            assert _state_of(issue) == "In Progress"
            issue.state = states["Testing"]
            issue.save(update_fields=["state"])
            assert session_client.post(url, {"branch_name": "feature/b"}, format="json").status_code == 200
        assert _state_of(issue) == "Testing"

    @pytest.mark.django_db
    @pytest.mark.parametrize("where", ["other_project", "other_workspace"])
    def test_item_outside_the_url_project_is_a_404_and_is_never_linked_or_moved(
        self, session_client, github, workspace, project, create_user, automation, where, activity_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        owner = create_user
        if where == "other_workspace":
            owner = User.objects.create(email="victim@example.com", username="victim")
            workspace_b = Workspace.objects.create(name="Victim", owner=owner, slug="victim-workspace")
        project_b = _make_project(workspace_b if where == "other_workspace" else workspace, owner, "Victim", "VI")
        states_b = _make_states(project_b)
        _enable(project_b, states_b)
        victim = _make_issue(project_b, states_b["Todo"], owner)

        url = _create_branch_url(workspace.slug, project.id, victim.id)
        with (
            patch("plane.app.views.github_sync.GitHubClient.get_branch_sha", return_value="c0"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = session_client.post(url, {"branch_name": "feature/vi-1"}, format="json")
        assert response.status_code == 404
        assert not IssueGitLink.objects.filter(issue=victim).exists()
        assert _state_of(victim) == "Todo"
        activity_delay.assert_not_called()

    @pytest.mark.django_db
    def test_already_linked_branch_is_idempotent_and_runs_no_rule(
        self, session_client, github, workspace, project, issue, states, automation, activity_delay
    ):
        _link_branch(issue)
        url = _create_branch_url(workspace.slug, project.id, issue.id)
        response = session_client.post(url, {"branch_name": "feature/tp-1"}, format="json")
        assert response.status_code == 200 and response.data["linked_existing"] is True
        assert _state_of(issue) == "Todo"
        activity_delay.assert_not_called()


# ---------------------------------------------------------------------------
# Reviews (cases 24-26b) and the review copy task
# ---------------------------------------------------------------------------


def _review_payload(
    github,
    state="changes_requested",
    review_id=701,
    submitted_at=None,
    body="Please rename the helper.",
    reviewer_id=777,
    action="submitted",
    number=17,
    head="feature/tp-1",
    author_association="MEMBER",
    private=False,
):
    return {
        "action": action,
        "installation": {"id": github.installation.installation_id},
        "repository": {
            "id": github.repository.github_repository_id,
            "full_name": REPO,
            "default_branch": "main",
            "private": private,
        },
        "pull_request": {
            "number": number,
            "head": {"ref": head},
            "base": {"ref": "main"},
            "user": {"id": AUTHOR_GITHUB_ID, "login": "octo-author"},
            "html_url": f"https://github.com/{REPO}/pull/{number}",
        },
        "review": {
            "id": review_id,
            "state": state,
            "body": body,
            "submitted_at": submitted_at or _tick(),
            "html_url": f"https://github.com/{REPO}/pull/{number}#pullrequestreview-{review_id}",
            "user": {"id": reviewer_id, "login": "octo-reviewer"},
            "author_association": author_association,
        },
    }


def _review(api_client, github, django_capture_on_commit_callbacks, delivery_id=None, **kwargs):
    payload = _review_payload(github, **kwargs)
    with django_capture_on_commit_callbacks(execute=True):
        _send(api_client, github, payload, event="pull_request_review", delivery_id=delivery_id)
    return payload


def _link_reviewer(workspace, **membership):
    """A Plane user linked to the payload's reviewer (GitHub id 777)."""
    reviewer = User.objects.create(email="reviewer@example.com", username="reviewer")
    Account.objects.create(user=reviewer, provider="github", provider_account_id="777", access_token="")
    WorkspaceMember.objects.create(workspace=workspace, member=reviewer, role=15, **membership)
    return reviewer


def _in_review(api_client, github, issues, django_capture_on_commit_callbacks):
    """Link the PR to every item (shared branch) and open it."""
    for item in issues:
        _link_branch(item)
    _deliver(api_client, github, django_capture_on_commit_callbacks)


@pytest.mark.contract
class TestReviewRules:
    @pytest.mark.django_db
    def test_case_26a_changes_requested_moves_to_todo_and_queues_the_copy(
        self, api_client, github, issue, automation, activity_delay, review_copy_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        assert _state_of(issue) == "In Review"
        activity_delay.reset_mock()

        _review(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "Todo"
        (call,) = _state_calls(activity_delay)
        assert json.loads(call["requested_data"])["github_pr"] == {"repo": REPO, "number": 17}
        review_copy_delay.assert_called_once()
        assert review_copy_delay.call_args.kwargs == {
            "installation_id": 92001,
            "repo": REPO,
            "pr_number": 17,
            "review_id": 701,
            "review_url": f"https://github.com/{REPO}/pull/17#pullrequestreview-701",
            "review_body": "Please rename the helper.",
            "reviewer_login": "octo-reviewer",
            "reviewer_github_id": 777,
            "pr_author_github_id": AUTHOR_GITHUB_ID,
            "head_ref": "feature/tp-1",
            "issue_ids": [str(issue.id)],
        }

    @pytest.mark.django_db
    def test_case_26b_items_in_todo_done_or_cancelled_stay_but_all_get_the_copy(
        self, api_client, github, project, states, create_user, automation, review_copy_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        items = {name: _make_issue(project, states[name], create_user, name) for name in ("Todo", "Done", "Cancelled")}
        items["Testing"] = _make_issue(project, states["Todo"], create_user, "Testing")
        _in_review(api_client, github, items.values(), django_capture_on_commit_callbacks)
        items["Testing"].state = states["Testing"]
        items["Testing"].save(update_fields=["state"])

        _review(api_client, github, django_capture_on_commit_callbacks)
        # In Review (the opened PR moved it) and Testing are both "started".
        assert {name: _state_of(item) for name, item in items.items()} == {
            "Todo": "Todo",
            "Done": "Done",
            "Cancelled": "Cancelled",
            "Testing": "Todo",
        }
        assert sorted(review_copy_delay.call_args.kwargs["issue_ids"]) == sorted(str(i.id) for i in items.values())

    @pytest.mark.django_db
    def test_case_24_latest_review_per_item_wins(
        self, api_client, github, issue, states, automation, review_copy_delay, django_capture_on_commit_callbacks
    ):
        automation.approved_state = states["Testing"]
        automation.save(update_fields=["approved_state"])
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        older, newer = _tick(), _tick()

        approve = {"state": "approved", "review_id": 1, "submitted_at": newer}
        _review(api_client, github, django_capture_on_commit_callbacks, **approve)
        assert _state_of(issue) == "Testing"
        # Another reviewer's earlier "changes requested" arrives late: ignored
        # for the state, but the review is still copied.
        _review(api_client, github, django_capture_on_commit_callbacks, review_id=2, submitted_at=older)
        assert _state_of(issue) == "Testing"
        assert review_copy_delay.call_count == 1
        link = IssueGitLink.objects.get(issue=issue, kind="pr")
        assert link.last_review_submitted_at == datetime.fromisoformat(newer)

        latest = _review(api_client, github, django_capture_on_commit_callbacks, review_id=3)
        assert _state_of(issue) == "Todo"
        # The same review again under another delivery id is not newer either.
        issue.state = states["In Review"]
        issue.save(update_fields=["state"])
        with django_capture_on_commit_callbacks(execute=True):
            _send(api_client, github, latest, event="pull_request_review")
        assert _state_of(issue) == "In Review"

    @pytest.mark.django_db
    @pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
    def test_reviews_by_owners_members_and_collaborators_count(
        self, api_client, github, issue, automation, association, review_copy_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, author_association=association)
        assert _state_of(issue) == "Todo"
        review_copy_delay.assert_called_once()

    @pytest.mark.django_db
    @pytest.mark.parametrize("association", ["CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "NONE", "missing"])
    def test_review_by_anyone_else_moves_nothing_and_is_not_copied(
        self, api_client, github, issue, automation, association, review_copy_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        # On a public repository any GitHub account can request changes.
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        payload = _review_payload(github, author_association=association, private=False)
        if association == "missing":
            del payload["review"]["author_association"]
        with django_capture_on_commit_callbacks(execute=True):
            _send(api_client, github, payload, event="pull_request_review")
        assert _state_of(issue) == "In Review"
        review_copy_delay.assert_not_called()
        assert IssueGitLink.objects.get(issue=issue, kind="pr").last_review_submitted_at is None

    @pytest.mark.django_db
    @pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR"])
    def test_review_by_a_linked_workspace_member_counts_whatever_github_reports(
        self, api_client, github, workspace, issue, automation, association, review_copy_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        # GitHub reports a private organization member as NONE or CONTRIBUTOR.
        _link_reviewer(workspace)
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, author_association=association)
        assert _state_of(issue) == "Todo"
        review_copy_delay.assert_called_once()

    @pytest.mark.django_db
    def test_approval_by_a_linked_workspace_member_applies_the_approved_target(
        self, api_client, github, workspace, issue, states, automation, django_capture_on_commit_callbacks
    ):
        automation.approved_state = states["Testing"]
        automation.save(update_fields=["approved_state"])
        _link_reviewer(workspace)
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, state="approved", author_association="NONE")
        assert _state_of(issue) == "Testing"

    @pytest.mark.django_db
    def test_any_review_on_a_private_repository_counts(
        self, api_client, github, issue, automation, review_copy_delay, django_capture_on_commit_callbacks
    ):
        # Only people with access to a private repository can review it.
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, author_association="NONE", private=True)
        assert _state_of(issue) == "Todo"
        review_copy_delay.assert_called_once()

    @pytest.mark.django_db
    @pytest.mark.parametrize("membership", ["other_workspace", "inactive"])
    def test_linked_reviewer_without_an_active_membership_in_the_items_workspace_does_not_count(
        self, api_client, github, workspace, create_user, issue, automation, membership, review_copy_delay,
        django_capture_on_commit_callbacks,
    ):  # fmt: skip
        if membership == "other_workspace":
            other = Workspace.objects.create(name="Other", owner=create_user, slug="other-workspace")
            _link_reviewer(other)
        else:
            _link_reviewer(workspace, is_active=False)
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, author_association="NONE")
        assert _state_of(issue) == "In Review"
        review_copy_delay.assert_not_called()
        assert IssueGitLink.objects.get(issue=issue, kind="pr").last_review_submitted_at is None

    @pytest.mark.django_db
    def test_case_25_dismissed_review_changes_nothing(
        self, api_client, github, issue, automation, review_copy_delay, django_capture_on_commit_callbacks
    ):
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, action="dismissed", state="dismissed")
        _review(api_client, github, django_capture_on_commit_callbacks, action="edited")
        assert _state_of(issue) == "In Review"
        review_copy_delay.assert_not_called()
        assert IssueGitLink.objects.get(issue=issue, kind="pr").last_review_submitted_at is None

    @pytest.mark.django_db
    def test_case_26_comment_only_review_changes_nothing(
        self, api_client, github, issue, automation, review_copy_delay, django_capture_on_commit_callbacks
    ):
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        _review(api_client, github, django_capture_on_commit_callbacks, state="commented")
        assert _state_of(issue) == "In Review"
        review_copy_delay.assert_not_called()
        assert IssueGitLink.objects.get(issue=issue, kind="pr").last_review_submitted_at is None

    @pytest.mark.django_db
    def test_case_1_review_redelivery_moves_and_copies_once(
        self, api_client, github, issue, states, automation, review_copy_delay, django_capture_on_commit_callbacks
    ):
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        payload = _review_payload(github)
        for _ in range(2):
            with django_capture_on_commit_callbacks(execute=True):
                _send(api_client, github, payload, event="pull_request_review", delivery_id="d-review")
            issue.state = states["In Review"]
            issue.save(update_fields=["state"])
        assert review_copy_delay.call_count == 1
        assert _state_of(issue) == "In Review"

    @pytest.mark.django_db
    def test_case_8_review_with_automation_off_records_the_review_only(
        self, api_client, github, issue, project, states, review_copy_delay, django_capture_on_commit_callbacks
    ):
        _enable(project, states, enabled=False)
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        issue.state = states["In Review"]
        issue.save(update_fields=["state"])
        _review(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "In Review"
        review_copy_delay.assert_not_called()
        assert IssueGitLink.objects.get(issue=issue, kind="pr").last_review_submitted_at is not None

    @pytest.mark.django_db
    @pytest.mark.parametrize("guard", ["suspended", "repo_disabled", "mapping_removed"])
    def test_case_29_review_for_inactive_installation_repo_or_mapping_is_a_noop(
        self, api_client, github, issue, automation, guard, review_copy_delay, django_capture_on_commit_callbacks
    ):
        _in_review(api_client, github, [issue], django_capture_on_commit_callbacks)
        if guard == "suspended":
            GithubAppInstallation.objects.filter(pk=github.installation.pk).update(is_active=False)
        elif guard == "repo_disabled":
            GithubEnabledRepository.objects.filter(pk=github.repository.pk).update(is_enabled=False)
        else:
            RepoProjectMapping.objects.filter(pk=github.mapping.pk).update(deleted_at=timezone.now())
        _review(api_client, github, django_capture_on_commit_callbacks)
        assert _state_of(issue) == "In Review"
        review_copy_delay.assert_not_called()


def _copy_review(issue_ids, inline=None, error=None, **overrides):
    from plane.bgtasks.github_review_task import copy_github_review_to_issues

    kwargs = {
        "installation_id": 92001,
        "repo": REPO,
        "pr_number": 17,
        "review_id": 701,
        "review_url": f"https://github.com/{REPO}/pull/17#pullrequestreview-701",
        "review_body": "Please rename the helper.\nAnd add a test.",
        "reviewer_login": "octo-reviewer",
        "reviewer_github_id": 777,
        "pr_author_github_id": AUTHOR_GITHUB_ID,
        "head_ref": "feature/tp-1",
        "issue_ids": [str(issue_id) for issue_id in issue_ids],
        **overrides,
    }
    with patch("plane.bgtasks.github_review_task.GitHubClient.for_installation") as for_installation:
        list_comments = for_installation.return_value.list_review_comments
        if error:
            list_comments.side_effect = error
        else:
            list_comments.return_value = inline or []
        copy_github_review_to_issues(**kwargs)
    return list_comments


INLINE = [
    {"path": "apps/api/views.py", "line": 12, "body": "Rename this."},
    {"path": "apps/api/models.py", "line": None, "original_line": 40, "body": "Outdated line\nstill matters."},
    {"path": "README.md", "body": "File-level note."},
]


@pytest.mark.contract
class TestReviewCopyTask:
    def test_worker_registers_the_review_copy_task(self):
        # Only the web process imports the task module (lazily); the worker
        # knows it from CELERY_IMPORTS or not at all.
        from plane import celery_app

        assert "plane.bgtasks.github_review_task" in celery_app.conf.imports
        celery_app.loader.import_default_modules()
        assert "plane.bgtasks.github_review_task.copy_github_review_to_issues" in celery_app.tasks

    @pytest.mark.django_db
    def test_case_26a_review_is_copied_with_summary_and_inline_comments(
        self, issue, activity_delay, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            list_comments = _copy_review([issue.id], inline=INLINE)
        list_comments.assert_called_once_with("acme", "widgets", 17, 701)
        (comment,) = _comments(issue)
        assert comment.external_id == "review:701"
        assert comment.comment_html == (
            "<p>Changes requested by <strong>octo-reviewer</strong> on "
            f'<a href="https://github.com/{REPO}/pull/17#pullrequestreview-701">PR #17</a></p>'
            "<p>Please rename the helper.</p><p>And add a test.</p>"
            "<ul>"
            "<li><p><code>apps/api/views.py:12</code> Rename this.</p></li>"
            "<li><p><code>apps/api/models.py:40</code> Outdated line<br>still matters.</p></li>"
            "<li><p><code>README.md</code> File-level note.</p></li>"
            "</ul>"
        )
        (call,) = _comment_calls(activity_delay)
        assert json.loads(call["requested_data"]) == {"id": str(comment.id), "comment_html": comment.comment_html}
        assert call["notification"] is True

    @pytest.mark.django_db
    def test_case_26a_empty_summary_copies_the_inline_comments_only(self, issue):
        _copy_review([issue.id], inline=INLINE[:1], review_body="")
        (comment,) = _comments(issue)
        assert comment.comment_html.endswith(
            "PR #17</a></p><ul><li><p><code>apps/api/views.py:12</code> Rename this.</p></li></ul>"
        )

    @pytest.mark.django_db
    def test_case_26a_inline_comments_past_the_cap_are_pointed_to_on_github(self, issue):
        from plane.services.github.client import MAX_REVIEW_COMMENTS

        inline = [{"path": "a.py", "line": n, "body": "Fix."} for n in range(1, MAX_REVIEW_COMMENTS + 1)]
        _copy_review([issue.id], inline=inline)
        html = _comments(issue)[0].comment_html
        assert html.count("<li>") == MAX_REVIEW_COMMENTS
        assert html.endswith("</ul><p>…and more comments on GitHub.</p>")

    @pytest.mark.django_db
    def test_case_26a_github_fetch_error_copies_summary_and_link_once(self, issue):
        import requests

        list_comments = _copy_review([issue.id], error=requests.ConnectionError("down"))
        assert list_comments.call_count == 1
        (comment,) = _comments(issue)
        assert "pullrequestreview-701" in comment.comment_html
        assert "<p>Please rename the helper.</p>" in comment.comment_html
        assert "Inline comments could not be loaded from GitHub" in comment.comment_html

    @pytest.mark.django_db
    def test_case_26a_github_text_is_escaped_never_rendered(self, issue):
        _copy_review(
            [issue.id],
            inline=[{"path": "<b>x.py</b>", "line": 1, "body": "<script>alert(1)</script>"}],
            review_body="<img src=x onerror=alert(1)>",
            reviewer_login='"><svg onload=alert(1)>',
            review_url="javascript:alert(1)",
        )
        html = _comments(issue)[0].comment_html
        for raw in ("<img", "<script", "<svg", "<b>", "javascript:", "<a "):
            assert raw not in html
        assert "&lt;img src=x onerror=alert(1)&gt;" in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "<code>&lt;b&gt;x.py&lt;/b&gt;:1</code>" in html
        assert "&quot;&gt;&lt;svg onload=alert(1)&gt;" in html

    @pytest.mark.django_db
    def test_case_26a_same_review_redelivered_is_not_copied_twice(self, issue, project, states, create_user):
        other = _make_issue(project, states["Todo"], create_user, "other")
        _copy_review([issue.id])
        _copy_review([issue.id, other.id])
        assert len(_comments(issue)) == 1
        assert len(_comments(other)) == 1

    @pytest.mark.django_db
    def test_case_26b_shared_branch_copies_to_every_item_skipping_deleted(self, issue, project, states, create_user):
        done = _make_issue(project, states["Done"], create_user, "done")
        deleted = _make_issue(project, states["Todo"], create_user, "deleted")
        Issue.all_objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())
        _copy_review([issue.id, done.id, deleted.id])
        assert len(_comments(issue)) == len(_comments(done)) == 1
        assert not IssueComment.all_objects.filter(issue_id=deleted.id).exists()

    @pytest.mark.django_db
    def test_comment_actor_is_the_reviewers_plane_user_else_the_d7_chain(self, issue, workspace, create_user):
        reviewer = User.objects.create(email="reviewer@example.com", username="reviewer")
        Account.objects.create(user=reviewer, provider="github", provider_account_id="777", access_token="")
        _copy_review([issue.id], review_id=1)
        # Not a workspace member yet: the PR author (unknown) -> branch link
        # (none) -> the item's creator.
        assert _comments(issue)[0].actor_id == create_user.id

        WorkspaceMember.objects.create(workspace=workspace, member=reviewer, role=15)
        _copy_review([issue.id], review_id=2)
        assert IssueComment.objects.get(issue=issue, external_id="review:2").actor_id == reviewer.id


# ---------------------------------------------------------------------------
# Settings API
# ---------------------------------------------------------------------------


def _settings_url(slug, project_id):
    return f"/api/workspaces/{slug}/projects/{project_id}/github/state-automation/"


def _join(api_client, workspace, project, role):
    """A fresh user with this project role (None: not even a workspace member)."""
    user = User.objects.create(email=f"role-{role}@example.com", username=f"role-{role}")
    if role is not None:
        WorkspaceMember.objects.create(workspace=workspace, member=user, role=role)
        ProjectMember.objects.create(workspace=workspace, project=project, member=user, role=role, is_active=True)
    api_client.force_authenticate(user=user)
    return api_client


@pytest.mark.contract
class TestStateAutomationSettingsAPI:
    @pytest.mark.django_db
    def test_get_without_a_row_returns_the_d3_defaults_and_creates_nothing(
        self, session_client, workspace, project, states
    ):
        response = session_client.get(_settings_url(workspace.slug, project.id))
        assert response.status_code == 200
        assert response.json() == {
            "id": None,
            "enabled": False,
            "branch_linked_state_id": str(states["In Progress"].id),
            "ready_for_review_state_id": None,
            "changes_requested_state_id": str(states["Todo"].id),
            "approved_state_id": None,
            "merged_state_id": str(states["Done"].id),
            "merge_rule": "all_linked",
            "target_branch": "",
            "updated_at": None,
        }
        assert not GithubStateAutomation.objects.exists()

    @pytest.mark.django_db
    def test_first_patch_creates_the_row_from_defaults_then_applies_the_body(
        self, session_client, workspace, project, states
    ):
        url = _settings_url(workspace.slug, project.id)
        response = session_client.patch(
            url, {"enabled": True, "ready_for_review_state_id": str(states["In Review"].id)}, format="json"
        )
        assert response.status_code == 200, response.data
        row = GithubStateAutomation.objects.get(project=project)
        assert row.enabled is True
        assert row.workspace_id == workspace.id
        assert (row.branch_linked_state_id, row.ready_for_review_state_id) == (
            states["In Progress"].id,
            states["In Review"].id,
        )
        assert (row.changes_requested_state_id, row.approved_state_id, row.merged_state_id) == (
            states["Todo"].id,
            None,
            states["Done"].id,
        )
        assert response.json()["id"] == str(row.id) and response.json()["updated_at"]

        response = session_client.patch(
            url, {"merged_state_id": None, "merge_rule": "closes_only", "target_branch": "release/v2"}, format="json"
        )
        assert response.status_code == 200, response.data
        row.refresh_from_db()
        assert (row.enabled, row.merged_state_id, row.merge_rule, row.target_branch) == (
            True,
            None,
            "closes_only",
            "release/v2",
        )
        assert response.json()["ready_for_review_state_id"] == str(states["In Review"].id)
        assert GithubStateAutomation.objects.count() == 1

    @pytest.mark.django_db
    def test_concurrent_first_patch_re_reads_the_row_the_other_request_created(
        self, session_client, workspace, project, states
    ):
        from plane.app.views import github_sync

        winner = GithubStateAutomation.objects.create(project=project, enabled=False)
        real = github_sync.GithubStateAutomationEndpoint._locked_row
        with patch.object(
            github_sync.GithubStateAutomationEndpoint, "_locked_row", side_effect=[None, real(project.id)]
        ):
            response = session_client.patch(_settings_url(workspace.slug, project.id), {"enabled": True}, format="json")
        assert response.status_code == 200, response.data
        assert response.json()["id"] == str(winner.id)
        assert GithubStateAutomation.objects.get().enabled is True

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "body",
        [
            {"unknown": 1},
            {"enabled": True, "project_id": "x"},
            {"enabled": None},
            {"merge_rule": "everything"},
            {"target_branch": "a" * 256},
            {"target_branch": "has space"},
            {"target_branch": "feature/../main"},
            {"merged_state_id": "not-a-uuid"},
            {"merged_state_id": str(uuid.uuid4())},
        ],
    )
    def test_invalid_body_is_a_400_field_error(self, session_client, workspace, project, states, body):
        response = session_client.patch(_settings_url(workspace.slug, project.id), body, format="json")
        assert response.status_code == 400
        assert set(response.json()) <= set(body)
        assert not GithubStateAutomation.objects.exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("which", ["other_project", "triage", "deleted"])
    def test_state_must_be_a_live_state_of_this_project(
        self, session_client, workspace, project, states, create_user, which
    ):
        if which == "other_project":
            state = _make_states(_make_project(workspace, create_user, "Other", "OT"))["Done"]
        elif which == "triage":
            state = states["Triage"]
        else:
            state = states["Done"]
            State.all_state_objects.filter(pk=state.pk).update(deleted_at=timezone.now())
        response = session_client.patch(
            _settings_url(workspace.slug, project.id), {"merged_state_id": str(state.id)}, format="json"
        )
        assert response.status_code == 400
        assert list(response.json()) == ["merged_state_id"]

    @pytest.mark.django_db
    def test_member_can_read_but_not_change(self, api_client, workspace, project, states):
        client = _join(api_client, workspace, project, role=15)
        assert client.get(_settings_url(workspace.slug, project.id)).status_code == 200
        response = client.patch(_settings_url(workspace.slug, project.id), {"enabled": True}, format="json")
        assert response.status_code == 403
        assert not GithubStateAutomation.objects.exists()

    @pytest.mark.django_db
    def test_guest_cannot_read(self, api_client, workspace, project, states):
        client = _join(api_client, workspace, project, role=5)
        assert client.get(_settings_url(workspace.slug, project.id)).status_code == 403

    @pytest.mark.django_db
    def test_anonymous_request_is_a_401(self, api_client, workspace, project, states):
        url = _settings_url(workspace.slug, project.id)
        assert api_client.get(url).status_code == 401
        assert api_client.patch(url, {"enabled": True}, format="json").status_code == 401
        assert not GithubStateAutomation.objects.exists()

    @pytest.mark.django_db
    def test_outsider_can_neither_read_nor_change(self, api_client, workspace, project, states):
        client = _join(api_client, workspace, project, role=None)
        url = _settings_url(workspace.slug, project.id)
        assert client.get(url).status_code in (403, 404)
        assert client.patch(url, {"enabled": True}, format="json").status_code in (403, 404)
        assert not GithubStateAutomation.objects.exists()

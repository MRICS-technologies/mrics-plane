# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# Python imports
import hashlib
import hmac
import logging
import re
from datetime import datetime, timedelta
from urllib.parse import urlencode

# Third party imports
import requests
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.http import HttpResponse, HttpResponseRedirect
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

# Module imports
from .base import BaseAPIView, BaseViewSet
from plane.app.permissions import ROLE, allow_permission
from plane.app.serializers.github_sync import (
    GithubAppInstallationSerializer,
    GithubEnabledRepositorySerializer,
    GithubStateAutomationSerializer,
    IssueGitLinkSerializer,
    ProjectTeamRepositoryWriteSerializer,
    RepoProjectMappingSerializer,
)
from plane.authentication.utils.host import base_host
from plane.db.models import Issue, Project, ProjectTeam, Team, Workspace
from plane.db.models.integration.github_sync import (
    GithubStateAutomation,
    GithubWebhookDelivery,
    IssueGitLink,
    ProjectTeamRepository,
    RepoProjectMapping,
)
from plane.db.models.integration.github_app import GithubAppInstallation, GithubEnabledRepository
from plane.services.github.client import (
    GITHUB_APP_CREDENTIALS_REJECTED,
    GITHUB_APP_NOT_INSTALLED,
    GITHUB_APP_SUSPENDED,
    GitHubClient,
    GitHubInstallationUnavailable,
)
from plane.services.github.credentials import get_github_app_credentials
from plane.services.github.installations import (
    GITHUB_APP_NO_REPOSITORY_ACCESS,
    GITHUB_REPOSITORY_OUTDATED,
    installation_error,
    mapping_installations,
    mark_uninstalled,
    rebind_repositories,
    rebindable_repositories,
    replaced_installation_error,
    soft_delete_installations,
)
from plane.services.github.state_automation import (
    TARGET_FIELDS,
    automate_branch_link,
    automate_pull_request,
    automate_review,
    default_targets,
)
from plane.services.github.team_repo import mapping_team_hints, pick_branch_mapping
from plane.services.github.setup_state import (
    consume as consume_setup_state,
    issue as issue_setup_state,
    STATE_TTL_SECONDS,
)

# "plane.api" has a handler in production LOGGING; a logger named after this module does not.
logger = logging.getLogger("plane.api")

# GitHub caps a delivery at ~25MB, but this endpoint only ever needs a
# `pull_request` event payload -- reject anything past 1 MiB before HMAC or
# JSON work touches it.
MAX_WEBHOOK_BODY_BYTES = 1024 * 1024

# I7: hard cap on how many repositories one bulk save can touch -- the repo
# picker never needs more than this in a single save, and it bounds the
# transaction opened around the update_or_create loop.
MAX_BULK_REPOSITORIES = 200

# pull_request.action values this slice understands; anything else (edited,
# labeled, assigned, ...) is acknowledged with no state change.
_OPEN_ACTIONS = {"opened", "reopened", "ready_for_review", "converted_to_draft"}
_CLOSE_ACTIONS = {"closed"}
_SYNC_ACTIONS = {"synchronize"}

# X-GitHub-Event values this view parses the body for; any other event is
# still recorded as a delivery (for dedup) but never JSON-decoded.
_HANDLED_EVENTS = {"pull_request", "pull_request_review", "installation", "installation_repositories"}
# GitHub's actual `installation.action` values are "suspend"/"unsuspend";
# the "suspended"/"unsuspended" spellings are accepted defensively.
_SUSPEND_ACTIONS = {"suspend", "suspended"}
_UNSUSPEND_ACTIONS = {"unsuspend", "unsuspended"}

_INSTALLATION_ERRORS = {
    GITHUB_APP_NOT_INSTALLED: (
        "The GitHub app is no longer installed on {account}. Reconnect it in Workspace settings → GitHub."
    ),
    GITHUB_APP_SUSPENDED: (
        "The GitHub app is suspended on {account}. "
        "Unsuspend it in that account's GitHub settings, under Installed GitHub Apps."
    ),
    GITHUB_APP_CREDENTIALS_REJECTED: (
        "GitHub rejected this server's GitHub App credentials. "
        "Ask your instance admin to check the GitHub App settings."
    ),
    GITHUB_APP_NO_REPOSITORY_ACCESS: (
        "The GitHub app is connected to {account} but has no access to {repo}. "
        "Give it access on GitHub, then open the repository list in Workspace settings → GitHub. "
        "If the repository belongs to another account, remove it in Project settings → GitHub."
    ),
    GITHUB_REPOSITORY_OUTDATED: (
        "{repo} is attached through an earlier installation of the GitHub app. "
        "Remove it in Project settings → GitHub, then attach it again if it is missing."
    ),
}


def _installation_unavailable_response(code, account, mapping=None):
    """`mapping` is the one a branch was asked for: "reconnect it" is no help
    when its workspace has another, active installation already."""
    if mapping and code == GITHUB_APP_NOT_INSTALLED:
        code, account = replaced_installation_error(mapping) or (code, account)
    error = _INSTALLATION_ERRORS[code].format(account=account, repo=mapping.github_repo if mapping else "")
    return Response({"error": error, "code": code}, status=status.HTTP_409_CONFLICT)


def _github_refusal_response(error, installation, account, mapping=None):
    """GitHub itself refused. "Not installed" is as good as the uninstall
    webhook, which GitHub never sends twice."""
    if installation and error.code == GITHUB_APP_NOT_INSTALLED and mark_uninstalled(installation):
        logger.warning(
            "GitHub no longer knows installation %s on %s: marked as uninstalled",
            installation.installation_id,
            installation.account_login,
        )
    return _installation_unavailable_response(error.code, account, mapping)


def _no_installation_response(slug):
    """The answer for a workspace without an active installation: what became
    of the one it had, or a 422 when it never had any."""
    installation = (
        GithubAppInstallation.all_objects.filter(workspace__slug=slug)
        .order_by(F("deleted_at").desc(nulls_first=True), "-created_at")
        .first()
    )
    error_code = installation_error(installation) if installation else None
    if error_code:
        return _installation_unavailable_response(error_code, installation.account_login)
    return Response(
        {"error": "No active GitHub installation for this workspace."}, status=status.HTTP_422_UNPROCESSABLE_ENTITY
    )


# ---------------------------------------------------------------------------
# S1: RepoProjectMappingViewSet (hardened for S2)
# ---------------------------------------------------------------------------


class RepoProjectMappingViewSet(BaseViewSet):
    model = RepoProjectMapping
    serializer_class = RepoProjectMappingSerializer

    def get_queryset(self):
        return RepoProjectMapping.objects.filter(
            workspace__slug=self.kwargs.get("slug"), project_id=self.kwargs.get("project_id")
        )

    @staticmethod
    def _lock_project(project_id):
        # Serialises attach / set-default / delete on one project. The
        # one-live-default constraint is not deferrable, so concurrent writers
        # must never interleave their unset-old / set-new default steps.
        # no_key: still excludes other writers here, but lets concurrent FK
        # inserts that reference the project (new issues, ...) through.
        return Project.objects.select_for_update(no_key=True).filter(pk=project_id).first()

    @allow_permission([ROLE.ADMIN, ROLE.MEMBER])
    def list(self, request, slug, project_id):
        mappings = list(
            self.get_queryset().select_related("repository__installation").order_by("-is_default", "created_at")
        )
        hints = mapping_team_hints(slug, project_id, request.user, mappings)
        context = {"installations": mapping_installations(mappings)}
        data = [
            {**item, **hints[mapping.id]}
            for item, mapping in zip(self.serializer_class(mappings, many=True, context=context).data, mappings)
        ]
        return Response(data, status=status.HTTP_200_OK)

    @allow_permission([ROLE.ADMIN])
    def create(self, request, slug, project_id):
        try:
            project = Project.objects.get(workspace__slug=slug, pk=project_id)
        except Project.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        serializer = self.serializer_class(data=request.data, context={"project": project})
        serializer.is_valid(raise_exception=True)
        github_repo = serializer.validated_data["github_repo"]
        repository = serializer.validated_data.get("repository")
        already_attached = Q(github_repo=github_repo)
        if repository:
            # A repository renamed on GitHub keeps its old name on the live
            # mapping, so match the enabled repository as well as the name.
            already_attached |= Q(repository=repository)

        with transaction.atomic():
            self._lock_project(project.pk)
            if RepoProjectMapping.objects.filter(already_attached, project=project).exists():
                return Response(
                    {"error": "This repository is already attached to this project."},
                    status=status.HTTP_409_CONFLICT,
                )
            # The first repository attached becomes the default; later ones
            # never steal it (the model field defaults to True).
            is_default = not RepoProjectMapping.objects.filter(project=project, is_default=True).exists()

            try:
                with transaction.atomic():
                    serializer.save(workspace=project.workspace, project=project, is_default=is_default)
            except IntegrityError:
                # F1: unique_together=["project", "github_repo"] is unconditional
                # (no deleted_at__isnull=True partial constraint), so a
                # soft-deleted row from a prior disconnect/reset still occupies
                # the slot -- revive it instead of leaving reconnect permanently
                # 409ing, mirroring _write_github_app_configuration's revival.
                existing = RepoProjectMapping.all_objects.filter(
                    project=project, github_repo=github_repo, deleted_at__isnull=False
                ).first()
                if not existing:
                    return Response(
                        {"error": "A mapping conflict occurred (duplicate or constraint violation)."},
                        status=status.HTTP_409_CONFLICT,
                    )
                for field, value in serializer.validated_data.items():
                    setattr(existing, field, value)
                existing.is_default = is_default
                existing.deleted_at = None
                # Re-attached counts as newest for ordering and promotion.
                existing.created_at = timezone.now()
                existing.save()
                return Response(self.serializer_class(existing).data, status=status.HTTP_201_CREATED)

        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @allow_permission([ROLE.ADMIN])
    def partial_update(self, request, slug, project_id, pk):
        # Only "make this the default" is supported; the default moves by
        # picking another repository, never by un-setting the current one.
        if request.data != {"is_default": True}:
            return Response(
                {"error": 'Only {"is_default": true} is supported.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            self._lock_project(project_id)
            try:
                mapping = self.get_queryset().get(pk=pk)
            except RepoProjectMapping.DoesNotExist:
                return Response(status=status.HTTP_404_NOT_FOUND)
            if not mapping.is_default:
                # Unset the old default first: the partial unique constraint
                # is checked per statement.
                self.get_queryset().filter(is_default=True).update(is_default=False, updated_at=timezone.now())
                mapping.is_default = True
                mapping.save(update_fields=["is_default", "updated_at"])
        return Response(self.serializer_class(mapping).data, status=status.HTTP_200_OK)

    @allow_permission([ROLE.ADMIN])
    def destroy(self, request, slug, project_id, pk):
        with transaction.atomic():
            self._lock_project(project_id)
            try:
                mapping = self.get_queryset().get(pk=pk)
            except RepoProjectMapping.DoesNotExist:
                return Response(status=status.HTTP_404_NOT_FOUND)
            # Direct soft delete; the team repositories pointing at it (the
            # only rows referencing a mapping) go with it, hard-deleted.
            mapping.deleted_at = timezone.now()
            mapping.save(update_fields=["deleted_at", "updated_at"])
            ProjectTeamRepository.all_objects.filter(mapping=mapping).delete()
            if mapping.is_default:
                # Keep the project with a default while any repository is left.
                successor = self.get_queryset().order_by("created_at").first()
                if successor:
                    successor.is_default = True
                    successor.save(update_fields=["is_default", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class ProjectTeamRepositoryViewSet(BaseViewSet):
    """Per team attached to the project, the project mapping its members'
    branches go to in this project; mapping_id null means the project default."""

    model = ProjectTeamRepository

    @staticmethod
    def _teams(slug, project_id):
        override = ProjectTeamRepository.objects.filter(
            team=OuterRef("pk"), project_id=project_id, mapping__deleted_at__isnull=True
        )
        # Members who left the workspace are not counted (as on the Teams page).
        return Team.objects.filter(
            Exists(ProjectTeam.objects.filter(team=OuterRef("pk"), project_id=project_id)), workspace__slug=slug
        ).annotate(
            mapping_id=Subquery(override.values("mapping_id")[:1]),
            member_count=Count(
                "team_members",
                filter=Q(
                    team_members__deleted_at__isnull=True,
                    team_members__member__member_workspace__workspace=F("workspace"),
                    team_members__member__member_workspace__is_active=True,
                    team_members__member__member_workspace__deleted_at__isnull=True,
                ),
                distinct=True,
            ),
        )

    @staticmethod
    def _row(team):
        return {
            "team": {"id": str(team.id), "name": team.name, "member_count": team.member_count},
            "mapping_id": str(team.mapping_id) if team.mapping_id else None,
        }

    @allow_permission([ROLE.ADMIN, ROLE.MEMBER])
    def list(self, request, slug, project_id):
        return Response([self._row(team) for team in self._teams(slug, project_id).order_by("name")])

    @allow_permission([ROLE.ADMIN])
    def update(self, request, slug, project_id, team_id):
        serializer = ProjectTeamRepositoryWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mapping_id = serializer.validated_data["mapping_id"]
        with transaction.atomic():
            # The project lock orders this after a concurrent mapping removal;
            # the team and mapping row locks after a team delete or a GitHub
            # disconnect, which soft-delete those rows before dropping their
            # team repositories.
            project = RepoProjectMappingViewSet._lock_project(project_id)
            team = (
                Team.objects.select_for_update(no_key=True, of=("self",))
                .filter(workspace__slug=slug, pk=team_id)
                .first()
            )
            if not project or not team:
                return Response(status=status.HTTP_404_NOT_FOUND)
            if not ProjectTeam.objects.filter(project=project, team=team).exists():
                return Response(
                    {"team_id": ["Attach the team to this project first."]}, status=status.HTTP_400_BAD_REQUEST
                )
            if mapping_id is None:
                ProjectTeamRepository.all_objects.filter(project=project, team=team).delete()
            else:
                mapping = (
                    RepoProjectMapping.objects.select_for_update(no_key=True, of=("self",))
                    .filter(workspace__slug=slug, project=project, pk=mapping_id)
                    .first()
                )
                if not mapping:
                    return Response(
                        {"mapping_id": ["Must be a repository attached to this project."]},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                ProjectTeamRepository.objects.update_or_create(
                    project=project, team=team, defaults={"mapping": mapping}
                )
        return Response(self._row(self._teams(slug, project_id).get(pk=team.pk)), status=status.HTTP_200_OK)


class GithubStateAutomationEndpoint(BaseAPIView):
    """A project's GitHub state automation. GET answers the D3 defaults with
    enabled=false (and null id) until the first PATCH creates the row."""

    @staticmethod
    def _locked_row(project_id):
        return GithubStateAutomation.objects.select_for_update().filter(project_id=project_id).first()

    @staticmethod
    def _data(row, project_id):
        if row is None:
            values = {"enabled": False, **default_targets(project_id), "merge_rule": "all_linked", "target_branch": ""}
            return {"id": None, **values, "updated_at": None}
        return {
            "id": row.id,
            "enabled": row.enabled,
            **{f"{field}_state_id": getattr(row, f"{field}_state_id") for field in TARGET_FIELDS},
            "merge_rule": row.merge_rule,
            "target_branch": row.target_branch,
            "updated_at": row.updated_at,
        }

    @allow_permission([ROLE.ADMIN, ROLE.MEMBER])
    def get(self, request, slug, project_id):
        row = GithubStateAutomation.objects.filter(workspace__slug=slug, project_id=project_id).first()
        return Response(self._data(row, project_id), status=status.HTTP_200_OK)

    @allow_permission([ROLE.ADMIN])
    def patch(self, request, slug, project_id):
        serializer = GithubStateAutomationSerializer(data=request.data, context={"project_id": project_id})
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            row = self._locked_row(project_id)
            if row is None:
                try:
                    with transaction.atomic():
                        row = GithubStateAutomation.objects.create(project_id=project_id, **default_targets(project_id))
                except IntegrityError:
                    # A concurrent first PATCH created the live row.
                    row = self._locked_row(project_id)
            for field, value in serializer.validated_data.items():
                setattr(row, field, value)
            row.save()
        return Response(self._data(row, project_id), status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# S1: IssueGitLinkViewSet (unchanged)
# ---------------------------------------------------------------------------


class IssueGitLinkViewSet(BaseViewSet):
    model = IssueGitLink
    serializer_class = IssueGitLinkSerializer

    def get_queryset(self):
        return IssueGitLink.objects.filter(
            workspace__slug=self.kwargs.get("slug"),
            project_id=self.kwargs.get("project_id"),
            issue_id=self.kwargs.get("issue_id"),
        )

    @allow_permission([ROLE.ADMIN, ROLE.MEMBER])
    def list(self, request, slug, project_id, issue_id):
        serializer = self.serializer_class(self.get_queryset(), many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# S1/P16: IssueCreateBranchEndpoint -- create a branch, or link an
# already-existing GitHub branch to the issue instead of 409ing.
# ---------------------------------------------------------------------------


class IssueCreateBranchEndpoint(BaseAPIView):
    @allow_permission([ROLE.ADMIN, ROLE.MEMBER])
    def post(self, request, slug, project_id, issue_id):
        # The permission check is on the URL's project: the item must be in it.
        if not Issue.issue_objects.filter(pk=issue_id, project_id=project_id, workspace__slug=slug).exists():
            return Response(status=status.HTTP_404_NOT_FOUND)
        branch_name = request.data.get("branch_name")
        if not branch_name:
            return Response({"error": "branch_name is required"}, status=status.HTTP_400_BAD_REQUEST)

        mapping = pick_branch_mapping(slug, project_id, request.user, request.data.get("repo"))
        if not mapping:
            return Response(
                {"error": "No GitHub repository mapping configured for this project"},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        # Repeat requests for a branch this issue is already linked to must be
        # idempotent -- a re-click of "Create" is a success, not a 409.
        live_link = IssueGitLink.objects.filter(
            issue_id=issue_id, github_repo=mapping.github_repo, kind="branch", ref=branch_name
        ).first()
        if live_link:
            serializer = IssueGitLinkSerializer(live_link)
            return Response(
                {"branch_name": live_link.ref, "url": live_link.url, "linked_existing": True, **serializer.data},
                status=status.HTTP_200_OK,
            )

        credentials = get_github_app_credentials()
        if not credentials:
            return Response({"error": "GitHub App is not configured"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        owner, _, name = mapping.github_repo.partition("/")
        installation, error_code = mapping_installations([mapping])[mapping.id]
        account = installation.account_login if installation else owner
        if error_code:
            return _installation_unavailable_response(error_code, account, mapping)

        client = GitHubClient(
            credentials.app_id,
            credentials.private_key,
            installation.installation_id if installation else mapping.github_installation_id,
            credentials.github_base_url,
            credentials.html_base_url,
        )
        try:
            existing_sha = client.get_branch_sha(owner, name, branch_name)
            if existing_sha:
                # The branch already exists on GitHub (eg. created manually) --
                # link it to the issue instead of dead-ending on a conflict.
                url = f"{client.html_base_url}/{owner}/{name}/tree/{branch_name}"
                result = {"branch_name": branch_name, "url": url, "sha": existing_sha}
            else:
                result = client.create_branch(owner, name, branch_name, mapping.base_branch)
        except NotImplementedError:
            return Response({"error": "GitHub App is not configured"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        except GitHubInstallationUnavailable as e:
            return _github_refusal_response(e, installation, account, mapping)
        except requests.RequestException:
            logger.warning("GitHub failed to create or look up a branch in %s", mapping.github_repo, exc_info=True)
            return Response(
                {"error": "GitHub could not complete this request. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except ValueError as e:  # The base branch is missing.
            return Response({"error": str(e)}, status=status.HTTP_409_CONFLICT)

        git_link = self._link_branch(mapping, issue_id, result["branch_name"], result["url"])
        automate_branch_link(issue_id, request.user.id)
        serializer = IssueGitLinkSerializer(git_link)
        return Response(
            {**result, "linked_existing": bool(existing_sha), **serializer.data},
            status=status.HTTP_200_OK if existing_sha else status.HTTP_201_CREATED,
        )

    @staticmethod
    def _link_branch(mapping, issue_id, ref, url):
        """Create or revive the IssueGitLink(kind="branch") identifying this
        issue/repo/ref, mirroring _upsert_pr_link's soft-delete revival so a
        prior disconnect/reset never permanently 409s a re-link."""
        filters = {"issue_id": issue_id, "github_repo": mapping.github_repo, "kind": "branch", "ref": ref}
        with transaction.atomic():
            live = IssueGitLink.objects.select_for_update().filter(**filters).first()
            if live:
                return live

            deleted = (
                IssueGitLink.all_objects.select_for_update()
                .filter(deleted_at__isnull=False, **filters)
                .order_by("-updated_at")
                .first()
            )
            if deleted:
                deleted.deleted_at = None
                deleted.workspace = mapping.workspace
                deleted.project = mapping.project
                deleted.url = url
                deleted.state = "open"
                deleted.detected_via = "manual"
                deleted.save(
                    update_fields=["deleted_at", "workspace", "project", "url", "state", "detected_via", "updated_at"]
                )
                return deleted

            try:
                with transaction.atomic():
                    return IssueGitLink.objects.create(
                        workspace=mapping.workspace,
                        project=mapping.project,
                        issue_id=issue_id,
                        github_repo=mapping.github_repo,
                        kind="branch",
                        ref=ref,
                        url=url,
                        state="open",
                        detected_via="manual",
                    )
            except IntegrityError:
                # A concurrent request created the live link first.
                return IssueGitLink.objects.get(**filters)


# ---------------------------------------------------------------------------
# P4: GitHubWebhookView -- signed `pull_request` webhook -> IssueGitLink
# ---------------------------------------------------------------------------


class GitHubWebhookThrottle(AnonRateThrottle):
    """Per-IP bucket for signed GitHub deliveries (GITHUB_WEBHOOK_RATE_LIMIT)."""

    scope = "github_webhook"

    def throttle_failure(self):
        # GitHub does not retry a failed delivery, so make the drop visible.
        logger.warning("GitHub webhook: signed delivery throttled, raise GITHUB_WEBHOOK_RATE_LIMIT and redeliver it")
        return False


class GitHubWebhookView(BaseAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    # Throttled in post() after the signature check: signed deliveries are
    # charged to GitHubWebhookThrottle, everything else to the usual anon
    # bucket. Counting first would let anyone burning the anon budget from a
    # shared IP (or the proxy's, when NUM_PROXIES does not match the
    # deployment) get real GitHub deliveries 429'd. The cost: an unsigned
    # request now pays one config read and an HMAC over a body capped at
    # MAX_WEBHOOK_BODY_BYTES before it counts.
    throttle_classes = []

    def _throttle(self, request, throttle):
        # Same 429 + Retry-After DRF returns when throttle_classes trip.
        if not throttle.allow_request(request, self):
            self.throttled(request, throttle.wait())

    def _verify_signature(self, request):
        try:
            credentials = get_github_app_credentials()
        except Exception:
            return False

        if not credentials or not credentials.webhook_secret:
            # ponytail: fail closed -- an unconfigured/undecryptable P1 app
            # configuration must reject the webhook, never 500 it.
            return False

        secret = credentials.webhook_secret
        signature = request.headers.get("X-Hub-Signature-256", "")
        # compare_digest raises TypeError on non-ASCII str; treat it as a mismatch.
        if not signature.isascii() or not signature.startswith("sha256="):
            return False

        expected = "sha256=" + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)

    def post(self, request):
        # Body size is checked first in this view; the route is also excluded
        # from API-token body logging so raw webhook data cannot be persisted.
        if len(request.body) > MAX_WEBHOOK_BODY_BYTES:
            return Response(status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        if not self._verify_signature(request):
            self._throttle(request, AnonRateThrottle())
            return Response({"error": "Invalid signature"}, status=status.HTTP_401_UNAUTHORIZED)
        self._throttle(request, GitHubWebhookThrottle())

        event = request.headers.get("X-GitHub-Event", "")
        delivery_id = request.headers.get("X-GitHub-Delivery", "")
        if not delivery_id:
            return Response(status=status.HTTP_200_OK)

        # Parse signed payloads before recording the delivery. A bad JSON body
        # must not poison GitHub's retry/dedup path.
        payload = request.data if event in _HANDLED_EVENTS else None
        installation_id = (payload.get("installation") or {}).get("id") if payload else None
        try:
            with transaction.atomic():
                GithubWebhookDelivery.objects.create(
                    delivery_id=delivery_id, event=event, installation_id=installation_id
                )
                if payload is not None:
                    if event == "pull_request":
                        self._process_pull_request(payload or {})
                    elif event == "pull_request_review":
                        self._process_pull_request_review(payload or {})
                    elif event == "installation":
                        self._process_installation(payload or {})
                    elif event == "installation_repositories":
                        self._process_installation_repositories(payload or {})
        except IntegrityError:
            # A live delivery id can be created only once. GitHub retries are
            # intentionally acknowledged without duplicating side effects.
            return Response(status=status.HTTP_200_OK)
        return Response(status=status.HTTP_200_OK)

    def _process_installation(self, payload):
        action = payload.get("action")
        installation_id = (payload.get("installation") or {}).get("id")
        if not installation_id:
            return

        if action == "created":
            # The verified /github/setup/ callback is the source of truth for
            # attaching a new installation to a workspace; this event carries
            # no trustworthy workspace binding of its own, so it is a no-op.
            return

        installation = GithubAppInstallation.objects.filter(installation_id=installation_id).first()
        if not installation:
            return

        if action == "deleted":
            mark_uninstalled(installation)
        elif action in _SUSPEND_ACTIONS:
            installation.is_active = False
            installation.suspended_at = timezone.now()
            installation.save(update_fields=["is_active", "suspended_at", "updated_at"])
        elif action in _UNSUSPEND_ACTIONS:
            installation.is_active = True
            installation.suspended_at = None
            installation.save(update_fields=["is_active", "suspended_at", "updated_at"])

    def _process_installation_repositories(self, payload):
        if payload.get("action") != "removed":
            return
        installation_id = (payload.get("installation") or {}).get("id")
        if not installation_id:
            return
        installation = GithubAppInstallation.objects.filter(installation_id=installation_id).first()
        if not installation:
            return
        repo_ids = [repo.get("id") for repo in payload.get("repositories_removed") or [] if repo.get("id")]
        if not repo_ids:
            return
        GithubEnabledRepository.objects.filter(installation=installation, github_repository_id__in=repo_ids).update(
            is_enabled=False, updated_at=timezone.now()
        )

    @staticmethod
    def _repo_mappings(payload):
        """(installation, project mappings) for a signed PR-scoped payload,
        or (None, []) unless the installation is active, the repository
        enabled and mapped to at least one project of its workspace."""
        installation_id = (payload.get("installation") or {}).get("id")
        repo_payload = payload.get("repository") or {}
        repo_github_id = repo_payload.get("id")
        repo_full_name = repo_payload.get("full_name")
        pr_number = (payload.get("pull_request") or {}).get("number")
        if not (installation_id and repo_github_id and repo_full_name and pr_number):
            return None, []

        installation = GithubAppInstallation.objects.filter(installation_id=installation_id, is_active=True).first()
        if not installation:
            return None, []
        enabled_repo = GithubEnabledRepository.objects.filter(
            installation=installation, github_repository_id=repo_github_id, is_enabled=True
        ).first()
        if not enabled_repo:
            return None, []
        mappings = list(
            RepoProjectMapping.objects.filter(repository=enabled_repo, workspace=installation.workspace)
            .select_related("project")
            .order_by("project_id")
        )
        return (installation, mappings) if mappings else (None, [])

    def _process_pull_request(self, payload):
        installation, mappings = self._repo_mappings(payload)
        if not mappings:
            return
        repo_full_name = payload["repository"]["full_name"]
        pr_payload = payload["pull_request"]
        pr_number = pr_payload["number"]

        # GitHub sends an object here. Treat a malformed signed payload as an
        # uncorrelatable event rather than allowing it to raise a 500.
        head_payload = pr_payload.get("head") or {}
        head_ref = head_payload.get("ref", "") if isinstance(head_payload, dict) else ""
        state = self._resolve_state(payload.get("action"), pr_payload.get("merged", False))
        updated_at = self._parse_datetime(pr_payload.get("updated_at"))

        # State updates must continue to work even if the title/head no longer
        # contains a key. Existing links are accepted only when they belong to
        # this installation workspace and one of its current project mappings.
        # A shared branch can back more than one live PR link (one per linked
        # issue) -- update every one of them, never just the first.
        mapped_project_ids = {mapping.project_id for mapping in mappings}
        # Issue-id order: the same lock order as the review handler.
        existing_links = [
            link
            for link in IssueGitLink.objects.filter(
                workspace=installation.workspace, kind="pr", github_repo=repo_full_name, pr_number=pr_number
            )
            .select_related("project", "issue")
            .order_by("issue_id")
            if link.project_id in mapped_project_ids
        ]
        # Only items whose link this delivery updated (or found at the same
        # timestamp) are automated: a stale event changes nothing (case 2).
        accepted = []
        for link in existing_links:
            accepted.append(
                self._upsert_pr_link(
                    project=link.project,
                    issue=link.issue,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    ref=head_ref,
                    url=pr_payload.get("html_url", ""),
                    state=state,
                    updated_at=updated_at,
                    detected_via=link.detected_via,
                )
            )

        # Newly-matching issues (eg. the branch was shared with another issue
        # after this PR was opened) still need a link created for them, on top
        # of whatever already-known links were just updated above.
        already_linked_issue_ids = {link.issue_id for link in existing_links}
        resolved = self._resolve_issues(mappings, repo_full_name, head_ref, pr_payload.get("title") or "")
        for project, issue, detected_via in resolved:
            if issue.id in already_linked_issue_ids:
                continue
            accepted.append(
                self._upsert_pr_link(
                    project=project,
                    issue=issue,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    ref=head_ref,
                    url=pr_payload.get("html_url", ""),
                    state=state,
                    updated_at=updated_at,
                    detected_via=detected_via,
                )
            )
        # A title-matched PR whose branch is now linked to the item is a
        # branch match from here on (D4: its merge needs no Closes keyword).
        branch_issue_ids = {issue.id for _, issue, detected_via in resolved if detected_via == "branch"}
        accepted = [link for link in accepted if link]
        for link in accepted:
            if link.detected_via == "title" and link.issue_id in branch_issue_ids:
                link.detected_via = "branch"
                link.save(update_fields=["detected_via", "updated_at"])
        automate_pull_request(payload, accepted)

    def _process_pull_request_review(self, payload):
        # Only a submitted review decides anything; edited/dismissed don't (case 25).
        if payload.get("action") != "submitted":
            return
        installation, mappings = self._repo_mappings(payload)
        if not mappings:
            return
        mapped_project_ids = {mapping.project_id for mapping in mappings}
        links = (
            IssueGitLink.objects.select_for_update(of=("self",))
            .filter(
                workspace=installation.workspace,
                kind="pr",
                github_repo=payload["repository"]["full_name"],
                pr_number=payload["pull_request"]["number"],
                project_id__in=mapped_project_ids,
            )
            .select_related("project")
            .order_by("issue_id")
        )
        automate_review(payload, list(links))

    @staticmethod
    def _resolve_issues(mappings, repo_full_name, head_ref, title):
        """Every issue this PR should be linked to. A branch may be linked to
        several issues at once (shared-branch, Phase 2) -- all of them win over
        the title/head issue-key fallback, deduplicated by issue id, ordered
        deterministically by project id then issue id."""
        branch_matches = []
        seen_issue_ids = set()
        if head_ref:
            for mapping in mappings:
                branch_links = (
                    IssueGitLink.objects.filter(
                        project=mapping.project, github_repo=repo_full_name, kind="branch", ref=head_ref
                    )
                    .select_related("issue")
                    .order_by("issue_id")
                )
                for branch_link in branch_links:
                    if branch_link.issue_id in seen_issue_ids:
                        continue
                    seen_issue_ids.add(branch_link.issue_id)
                    branch_matches.append((mapping.project, branch_link.issue, "branch"))
        if branch_matches:
            return branch_matches

        issue_matches = []
        for mapping in mappings:
            pattern = re.compile(rf"\b{re.escape(mapping.project.identifier)}-(\d+)\b", re.IGNORECASE)
            for value in (title, head_ref):
                match = pattern.search(value or "")
                if match:
                    issue = Issue.objects.filter(project=mapping.project, sequence_id=int(match.group(1))).first()
                    if issue:
                        issue_matches.append((mapping.project, issue, "title"))
                        break
        return [issue_matches[0]] if len(issue_matches) == 1 else []

    @staticmethod
    def _resolve_state(action, merged):
        if action in _OPEN_ACTIONS:
            return "open"
        if action in _CLOSE_ACTIONS:
            return "merged" if merged else "closed"
        if action in _SYNC_ACTIONS:
            return "open"
        return None

    @staticmethod
    def _parse_datetime(value):
        return parse_datetime(value) if value else None

    @staticmethod
    def _upsert_pr_link(project, issue, repo_full_name, pr_number, ref, url, state, updated_at, detected_via):
        """The PR link this event created or updated, or None if it was stale."""
        # `issue` is part of the identity now (Phase 2): a shared branch's PR
        # fans out to several issues, each holding its own live link for the
        # same repo/pr_number, so lookups must be scoped per issue too.
        filters = {
            "workspace": project.workspace,
            "kind": "pr",
            "github_repo": repo_full_name,
            "pr_number": pr_number,
            "issue": issue,
        }
        existing = IssueGitLink.objects.select_for_update().filter(**filters).first()
        if existing:
            return GitHubWebhookView._update_pr_link(existing, ref, url, state, updated_at)

        # Restore a soft-deleted matching PR instead of creating a duplicate
        # that the historic unique_together constraint would reject.
        deleted = IssueGitLink.all_objects.select_for_update().filter(**filters).order_by("-updated_at").first()
        if deleted:
            deleted.deleted_at = None
            deleted.issue = issue
            deleted.project = project
            deleted.ref = ref
            deleted.url = url
            deleted.state = state or "unknown"
            deleted.github_updated_at = updated_at
            deleted.detected_via = detected_via
            deleted.save(
                update_fields=[
                    "deleted_at",
                    "issue",
                    "project",
                    "ref",
                    "url",
                    "state",
                    "github_updated_at",
                    "detected_via",
                    "updated_at",
                ]
            )
            return deleted

        try:
            with transaction.atomic():
                return IssueGitLink.objects.create(
                    workspace=project.workspace,
                    project=project,
                    issue=issue,
                    github_repo=repo_full_name,
                    kind="pr",
                    ref=ref,
                    url=url,
                    state=state or "unknown",
                    pr_number=pr_number,
                    github_updated_at=updated_at,
                    detected_via=detected_via,
                )
        except IntegrityError:
            # A concurrent delivery created it first: lock it and apply this
            # event like any existing link, instead of losing that update.
            existing = IssueGitLink.objects.select_for_update().filter(**filters).first()
            return GitHubWebhookView._update_pr_link(existing, ref, url, state, updated_at) if existing else None

    @staticmethod
    def _update_pr_link(existing, ref, url, state, updated_at):
        """The locked `existing` link after this event, or None if the event
        is older than what the link already knows."""
        # An absent or older timestamp never regresses a known state.
        if existing.github_updated_at and (not updated_at or updated_at < existing.github_updated_at):
            return None
        # One GitHub action can send several events with the same timestamp
        # (eg. labeled + ready_for_review), in any order: the first one wrote
        # the link, the others still run the state rules. Redeliveries never
        # get here (deduplicated by delivery id).
        if updated_at and updated_at == existing.github_updated_at:
            return existing
        existing.ref = ref or existing.ref
        existing.url = url or existing.url
        if state:
            existing.state = state
        if updated_at:
            existing.github_updated_at = updated_at
        existing.save(update_fields=["ref", "url", "state", "github_updated_at", "updated_at"])
        return existing


# ---------------------------------------------------------------------------
# S2: Workspace Installation Endpoint
# ---------------------------------------------------------------------------


class WorkspaceInstallationEndpoint(BaseAPIView):
    @allow_permission([ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def get(self, request, slug):
        installation = GithubAppInstallation.objects.filter(workspace__slug=slug).first()
        if not installation:
            return Response(None, status=status.HTTP_200_OK)
        serializer = GithubAppInstallationSerializer(installation)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def post(self, request, slug):
        workspace = Workspace.objects.get(slug=slug)
        serializer = GithubAppInstallationSerializer(data=request.data, context={"workspace": workspace})
        if not serializer.is_valid():
            errors = serializer.errors
            if any(getattr(item, "code", None) == "conflict" for details in errors.values() for item in details):
                return Response(errors, status=status.HTTP_409_CONFLICT)
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Serialise installation creation per workspace. The pre-validation guard
            # above gives fast feedback, while this locked re-check closes the
            # concurrent-POST window without broadening S2 with a migration.
            with transaction.atomic():
                workspace = Workspace.objects.select_for_update().get(pk=workspace.pk)
                if GithubAppInstallation.objects.filter(workspace=workspace).exists():
                    return Response(
                        {"installation_id": "This workspace already has an active installation."},
                        status=status.HTTP_409_CONFLICT,
                    )
                serializer.save(workspace=workspace)
        except IntegrityError:
            return Response(
                {"installation_id": "This installation_id is already claimed by another workspace."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def delete(self, request, slug):
        installation = GithubAppInstallation.objects.filter(workspace__slug=slug).first()
        if not installation:
            return Response(status=status.HTTP_404_NOT_FOUND)
        force = str(request.query_params.get("force", "") or request.data.get("force", "")).lower() in (
            "1",
            "true",
        )
        # F4: legacy mappings (repository=None, github_installation_id set)
        # are invisible to a `repository__installation` filter alone.
        mapping_count = RepoProjectMapping.objects.filter(
            Q(repository__installation=installation)
            | Q(repository__isnull=True, github_installation_id=installation.installation_id)
        ).count()
        if mapping_count and not force:
            return Response(
                {
                    "error": "Remove project mappings before disconnecting this GitHub installation.",
                    "mapping_count": mapping_count,
                },
                status=status.HTTP_409_CONFLICT,
            )
        if force:
            # Repos + mappings are dropped too; git links are preserved so a
            # workspace keeps its PR link history after a forced disconnect.
            soft_delete_installations([installation])
            return Response(status=status.HTTP_204_NO_CONTENT)
        # Raw update: SoftDeleteModel.delete() would dispatch a Celery cascade
        # wiping enabled repos/mappings/git links -- Disconnect must only drop
        # the installation row itself (D3).
        GithubAppInstallation.all_objects.filter(pk=installation.pk).update(
            is_active=False, deleted_at=timezone.now(), updated_at=timezone.now()
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# P1 1.4: One-click install (Coolify pattern) -- state-verified callback
# ---------------------------------------------------------------------------


class WorkspaceGitHubInstallURLEndpoint(BaseAPIView):
    """Issues a one-time, workspace-bound `state` and the GitHub install URL
    that carries it. The browser is sent straight to GitHub; nothing here
    trusts anything the client supplies beyond the workspace in the URL."""

    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def post(self, request, slug):
        credentials = get_github_app_credentials()
        if not credentials or not credentials.app_slug:
            return Response(
                {"error": "GitHub App is not configured on this instance."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        workspace = Workspace.objects.get(slug=slug)

        # Re-connect (Coolify pattern): if the app is already installed on
        # GitHub, `installations/new` shows the Configure page instead of a
        # fresh install dialog and no callback fires, so a Disconnected
        # workspace could never re-attach. Uninstall the workspace's last
        # soft-deleted installation on GitHub first so the dialog is fresh
        # again. Best-effort: a first-time connect has no such row, and a
        # failure here (network, or 404 because it's already gone) must not
        # block the redirect -- the fresh-install flow below is the goal.
        stale = (
            GithubAppInstallation.all_objects.filter(workspace=workspace, deleted_at__isnull=False)
            .order_by("-updated_at")
            .first()
        )
        if stale and stale.installation_id:
            try:
                GitHubClient.for_installation(stale.installation_id).delete_installation(stale.installation_id)
            except requests.RequestException:
                logger.info(
                    "Best-effort GitHub uninstall failed for stale installation %s (workspace %s); "
                    "proceeding with install URL anyway.",
                    stale.installation_id,
                    workspace.id,
                )

        state = issue_setup_state("install", workspace_id=str(workspace.id), user_id=str(request.user.id))
        install_url = (
            f"{credentials.html_base_url}/apps/{credentials.app_slug}/installations/new?{urlencode({'state': state})}"
        )
        return Response(
            {"install_url": install_url, "expires_at": timezone.now() + timedelta(seconds=STATE_TTL_SECONDS)},
            status=status.HTTP_200_OK,
        )


class InstallationClaimedError(Exception):
    """Raised when a live (non-soft-deleted) installation row already belongs
    to a workspace other than the one attempting to claim it (B1)."""


class InstallationStaleError(Exception):
    """Raised when no installation row exists yet but the installation on
    GitHub pre-dates the state token: an old, unclaimed installation belongs
    to a different GitHub account and must not be attachable (B1 hardening)."""


class GitHubSetupCallbackEndpoint(BaseAPIView):
    """`AllowAny` + state-gated: GitHub redirects the installer's browser here
    after `installations/new`. The installation is looked up and verified
    against our own app id via GitHub before anything is persisted -- the
    query-string `installation_id`/`setup_action` are never trusted as-is."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        claim = consume_setup_state(request.query_params.get("state", ""), "install")
        if not claim:
            # I2: GitHub also lands here with no `state` at all whenever
            # `setup_on_update` fires (the installer edited repo access from
            # GitHub's UI). There is no workspace to redirect back to in that
            # case, so render a minimal page rather than raw JSON (D7: a root
            # redirect with a query is read by nothing).
            return HttpResponse(
                "<!doctype html><meta charset=utf-8><title>GitHub link expired</title>"
                "<div style='font-family:sans-serif;max-width:480px;margin:80px auto;line-height:1.6'>"
                "<h2>This GitHub link is invalid or expired</h2>"
                "<p>Go back to <b>Workspace Settings &rarr; GitHub</b> and click "
                "<b>Connect</b> again.</p></div>",
                content_type="text/html",
            )

        try:
            installation_id = int(request.query_params.get("installation_id", ""))
        except (TypeError, ValueError):
            return Response({"error": "invalid_installation_id"}, status=status.HTTP_400_BAD_REQUEST)

        workspace = Workspace.objects.filter(pk=claim.get("workspace_id")).first()
        if not workspace:
            return Response({"error": "invalid_workspace"}, status=status.HTTP_400_BAD_REQUEST)

        credentials = get_github_app_credentials()
        if not credentials:
            return Response({"error": "not_configured"}, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        web_url = base_host(request=request, is_app=True).rstrip("/")
        try:
            installation_data = GitHubClient.for_installation(installation_id).get_installation(installation_id)
        except GitHubInstallationUnavailable:  # Our private key is unusable.
            logger.warning("Could not verify GitHub installation %s", installation_id, exc_info=True)
            redirect_url = f"{web_url}/{workspace.slug}/settings/github/?{urlencode({'github': 'failed'})}"
            return HttpResponseRedirect(redirect_url)
        except requests.RequestException:
            return Response({"error": "verification_failed"}, status=status.HTTP_502_BAD_GATEWAY)

        if not installation_data or str(installation_data.get("app_id")) != str(credentials.app_id):
            return Response({"error": "installation_mismatch"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            installation = self._upsert_installation(
                workspace, installation_id, installation_data, claim.get("issued_at")
            )
        except InstallationClaimedError:
            # D4: 409s must land on the settings page (which toasts
            # ?github=failed), not raw JSON.
            redirect_url = f"{web_url}/{workspace.slug}/settings/github/?{urlencode({'github': 'failed'})}"
            return HttpResponseRedirect(redirect_url)
        except InstallationStaleError:
            # D5: distinct state so the page can explain the recovery path
            # (uninstall the app on GitHub, then Connect again here).
            redirect_url = f"{web_url}/{workspace.slug}/settings/github/?{urlencode({'github': 'stale'})}"
            return HttpResponseRedirect(redirect_url)

        try:
            if rebindable_repositories(installation).exists():
                client = GitHubClient.for_installation(installation_id)
                rebind_repositories(installation, client.list_installation_repositories())
        except Exception:
            # The installation is connected all the same, and opening the
            # repository picker rebinds again.
            logger.warning("Could not rebind the repositories of installation %s", installation_id, exc_info=True)

        redirect_url = f"{web_url}/{workspace.slug}/settings/github/?{urlencode({'github': 'connected'})}"
        return HttpResponseRedirect(redirect_url)

    @staticmethod
    def _upsert_installation(workspace, installation_id, installation_data, issued_at=None):
        account = installation_data.get("account") or {}
        fields = {
            "workspace": workspace,
            "account_login": account.get("login", ""),
            "account_type": account.get("type", ""),
            "account_avatar_url": account.get("avatar_url", ""),
            "repository_selection": installation_data.get("repository_selection", ""),
            "is_active": True,
            "suspended_at": None,
            "deleted_at": None,
            "last_synced_at": timezone.now(),
        }
        with transaction.atomic():
            installation = (
                GithubAppInstallation.all_objects.select_for_update().filter(installation_id=installation_id).first()
            )
            # B1: a *live* row (not soft-deleted) already claimed by a
            # different workspace must never be silently re-pointed. A
            # soft-deleted row is fair game -- that is the documented
            # reconnect-to-a-different-workspace path.
            already_claimed = (
                installation is not None
                and installation.deleted_at is None
                and installation.workspace_id != workspace.id
            )
            if already_claimed:
                raise InstallationClaimedError

            # I3/N6: a workspace holds at most one live installation. Free any
            # other live row this workspace already owns before attaching the
            # one being claimed here.
            for stale in (
                GithubAppInstallation.objects.select_for_update()
                .filter(workspace=workspace)
                .exclude(installation_id=installation_id)
            ):
                # Raw update, not .delete(): no SoftDelete Celery cascade
                # (D3) -- freeing the workspace's old claim must not wipe
                # its enabled repos / mappings / git links.
                GithubAppInstallation.all_objects.filter(pk=stale.pk).update(
                    is_active=False, deleted_at=timezone.now(), updated_at=timezone.now()
                )

            # D1: the freshness window applies unless the row already belongs
            # to THIS workspace (live or soft-deleted -- reviving your own
            # disconnect stays free). A soft-deleted row owned by ANOTHER
            # workspace is exactly the B1 takeover state: Disconnect leaves the
            # App installed on GitHub, so an attacker can replay the callback
            # for that id. It must pass through the window like no-row.
            if installation is None or installation.workspace_id != workspace.id:
                # Fresh-install window: with no row at all, only a JUST-created
                # installation may be attached -- an old unclaimed installation
                # belongs to a different GitHub account that never completed
                # setup here, and grabbing it would be the B1 takeover.
                if issued_at and installation_data.get("created_at"):
                    try:
                        created_dt = datetime.fromisoformat(str(installation_data["created_at"]).replace("Z", "+00:00"))
                        issued_dt = datetime.fromisoformat(issued_at)
                    except (TypeError, ValueError):
                        # D8: unparseable timestamps fail closed.
                        raise InstallationStaleError
                    if created_dt < issued_dt:
                        raise InstallationStaleError
                if installation is None:
                    try:
                        with transaction.atomic():
                            installation = GithubAppInstallation.objects.create(
                                installation_id=installation_id, **fields
                            )
                            return installation
                    except IntegrityError:
                        # D2: a live row with this installation_id appeared between
                        # our select and create. The unique constraint spans live
                        # rows only, so it must belong to another workspace -- never
                        # fall through to the unconditional overwrite below.
                        raise InstallationClaimedError
            for key, value in fields.items():
                setattr(installation, key, value)
            installation.save()
            return installation


# ---------------------------------------------------------------------------
# S2: Workspace Repositories Endpoints
# ---------------------------------------------------------------------------


class WorkspaceRepositoriesEndpoint(BaseAPIView):
    @allow_permission([ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def get(self, request, slug):
        installation = self._get_installation(slug)
        if not installation:
            return Response([], status=status.HTTP_200_OK)
        qs = GithubEnabledRepository.objects.filter(installation=installation)
        enabled_param = request.query_params.get("enabled")
        if enabled_param is not None:
            enabled_value = enabled_param.lower()
            if enabled_value not in {"true", "false"}:
                return Response(
                    {"enabled": "enabled must be true or false."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(is_enabled=enabled_value == "true")
        serializer = GithubEnabledRepositorySerializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def post(self, request, slug):
        installation = self._get_installation(slug)
        if not installation:
            if isinstance(request.data, list):
                return _no_installation_response(slug)
            return Response(
                {"error": "No active GitHub installation for this workspace."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        # The repo picker enables/disables many repositories in one save; the
        # panel's original single-object POST keeps working unchanged.
        if isinstance(request.data, list):
            return self._bulk_upsert(installation, request.data)
        return self._create_single(installation, request.data)

    @staticmethod
    def _create_single(installation, data):
        serializer = GithubEnabledRepositorySerializer(data=data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                installation = GithubAppInstallation.objects.select_for_update().get(pk=installation.pk)
                if GithubEnabledRepository.objects.filter(
                    installation=installation,
                    full_name=serializer.validated_data["full_name"],
                ).exists():
                    return Response(
                        {"full_name": "This repository is already enabled for this installation."},
                        status=status.HTTP_409_CONFLICT,
                    )
                serializer.save(installation=installation)
        except IntegrityError:
            return Response(
                {"github_repository_id": "This repository is already enabled for this installation."},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _bulk_upsert(installation, items):
        # I7: bound the batch before opening a transaction or calling GitHub.
        if len(items) > MAX_BULK_REPOSITORIES:
            return Response(
                {"error": f"Cannot update more than {MAX_BULK_REPOSITORIES} repositories in one request."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        credentials = get_github_app_credentials()
        if not credentials:
            return Response(
                {"error": "GitHub App is not configured on this instance."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        # I7: only repositories GitHub actually reports for this installation
        # may be written -- a client-supplied github_repository_id/full_name
        # is never trusted on its own.
        try:
            live_repositories = {
                repo.get("id"): repo
                for repo in GitHubClient.for_installation(installation.installation_id).list_installation_repositories()
            }
        except GitHubInstallationUnavailable as e:
            return _github_refusal_response(e, installation, installation.account_login)
        except requests.RequestException:
            return Response(
                {"error": "github_unavailable", "detail": "Could not reach GitHub. Please retry."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except NotImplementedError:
            return Response(
                {"error": "GitHub App is not configured on this instance."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        results = []
        errors = []
        with transaction.atomic():
            installation = GithubAppInstallation.objects.select_for_update().get(pk=installation.pk)
            # I6: repositories with a live project mapping can never be
            # disabled through the bulk save -- the mapping would keep
            # working (branch creation doesn't check is_enabled) while the
            # repo silently vanished from the picker.
            mapped_repository_ids = set(
                RepoProjectMapping.objects.filter(repository__installation=installation).values_list(
                    "repository__github_repository_id", flat=True
                )
            )
            for index, item in enumerate(items):
                serializer = GithubEnabledRepositorySerializer(data=item)
                if not serializer.is_valid():
                    errors.append({"index": index, "errors": serializer.errors})
                    continue
                validated = serializer.validated_data
                repository_id = validated["github_repository_id"]
                live_repo = live_repositories.get(repository_id)
                if not live_repo:
                    errors.append(
                        {
                            "index": index,
                            "errors": {"github_repository_id": "Repository not found on this installation."},
                        }
                    )
                    continue
                # D9: match by the stable GitHub repository id only -- a repo
                # renamed between picker load and save must not be rejected;
                # GitHub's own name is the source of truth here.
                if repository_id in mapped_repository_ids and not validated.get("is_enabled", True):
                    errors.append(
                        {
                            "index": index,
                            "errors": {"is_enabled": "Remove the project mapping before disabling this repository."},
                        }
                    )
                    continue
                repo, _ = GithubEnabledRepository.objects.update_or_create(
                    installation=installation,
                    github_repository_id=repository_id,
                    defaults={
                        "full_name": live_repo["full_name"],
                        "is_enabled": validated.get("is_enabled", True),
                        "private": live_repo.get("private", validated.get("private", False)),
                        "default_branch": live_repo.get("default_branch", validated.get("default_branch", "")),
                        "html_url": live_repo.get("html_url", validated.get("html_url", "")),
                    },
                )
                results.append(GithubEnabledRepositorySerializer(repo).data)
        if errors:
            return Response(
                {"results": results, "errors": errors},
                status=status.HTTP_207_MULTI_STATUS if results else status.HTTP_400_BAD_REQUEST,
            )
        return Response(results, status=status.HTTP_200_OK)

    @staticmethod
    def _get_installation(slug):
        return GithubAppInstallation.objects.filter(workspace__slug=slug, is_active=True).first()


class WorkspaceAvailableRepositoriesEndpoint(BaseAPIView):
    """Live view of every repository the installation can see, merged with
    this workspace's `GithubEnabledRepository` state. No cache table -- the
    repo picker is opened rarely enough that a direct GitHub call is fine."""

    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def get(self, request, slug):
        installation = WorkspaceRepositoriesEndpoint._get_installation(slug)
        if not installation:
            return _no_installation_response(slug)

        credentials = get_github_app_credentials()
        if not credentials:
            return Response(
                {"error": "GitHub App is not configured on this instance."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        try:
            repositories = GitHubClient.for_installation(installation.installation_id).list_installation_repositories()
        except GitHubInstallationUnavailable as e:
            return _github_refusal_response(e, installation, installation.account_login)
        except requests.RequestException:
            return Response(
                {"error": "github_unavailable", "detail": "Could not reach GitHub. Please retry."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except NotImplementedError:
            return Response(
                {"error": "GitHub App is not configured on this instance."},
                status=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        rebind_repositories(installation, repositories)
        enabled_by_repo_id = {
            repo.github_repository_id: repo
            for repo in GithubEnabledRepository.objects.filter(installation=installation)
        }

        def _is_enabled(repo_id):
            enabled_row = enabled_by_repo_id.get(repo_id)
            return bool(enabled_row and enabled_row.is_enabled)

        data = [
            {
                "github_repository_id": repo.get("id"),
                "full_name": repo.get("full_name", ""),
                "private": bool(repo.get("private", False)),
                "default_branch": repo.get("default_branch", ""),
                "html_url": repo.get("html_url", ""),
                "is_enabled": _is_enabled(repo.get("id")),
            }
            for repo in repositories
        ]
        installation.last_synced_at = timezone.now()
        installation.save(update_fields=["last_synced_at", "updated_at"])
        return Response(data, status=status.HTTP_200_OK)


class WorkspaceRepositoryDetailEndpoint(BaseAPIView):
    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def patch(self, request, slug, repo_id):
        installation = WorkspaceRepositoriesEndpoint._get_installation(slug)
        if not installation:
            return Response(status=status.HTTP_404_NOT_FOUND)
        try:
            repo = GithubEnabledRepository.objects.get(pk=repo_id, installation=installation)
        except GithubEnabledRepository.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)

        # Only allow is_enabled and full_name to be patched.
        allowed_keys = {"is_enabled", "full_name"}
        unsupported_keys = set(request.data).difference(allowed_keys)
        if unsupported_keys:
            return Response(
                {"error": "Only is_enabled and full_name can be updated."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        allowed = {key: request.data[key] for key in allowed_keys if key in request.data}
        if not allowed:
            return Response(
                {"error": "Provide is_enabled or full_name to update this repository."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = GithubEnabledRepositorySerializer(repo, data=allowed, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        if (
            "full_name" in serializer.validated_data
            and GithubEnabledRepository.objects.filter(
                installation=installation,
                full_name=serializer.validated_data["full_name"],
            )
            .exclude(pk=repo.pk)
            .exists()
        ):
            return Response(
                {"full_name": "This repository is already enabled for this installation."},
                status=status.HTTP_409_CONFLICT,
            )
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)

    @allow_permission([ROLE.ADMIN], level="WORKSPACE")
    def delete(self, request, slug, repo_id):
        installation = WorkspaceRepositoriesEndpoint._get_installation(slug)
        if not installation:
            return Response(status=status.HTTP_404_NOT_FOUND)
        try:
            repo = GithubEnabledRepository.objects.get(pk=repo_id, installation=installation)
        except GithubEnabledRepository.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if RepoProjectMapping.objects.filter(repository=repo).exists():
            return Response(
                {"error": "Remove project mappings before deleting this GitHub repository."},
                status=status.HTTP_409_CONFLICT,
            )
        repo.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

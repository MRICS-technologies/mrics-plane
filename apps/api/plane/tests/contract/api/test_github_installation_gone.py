# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Contract tests for a GitHub App installation that is uninstalled, suspended
or refused, and for the reinstall that follows.

GitHub is faked at `requests` level (`FakeGitHub`), so the real client runs:
token mint, token cache and the retry on a 401 included.
"""

import re
from datetime import timedelta
from unittest.mock import patch

import pytest
import requests
from django.core.cache import cache
from django.utils import timezone

from plane.db.models import Issue, Project, ProjectMember
from plane.db.models.integration.github_app import GithubAppInstallation, GithubEnabledRepository
from plane.db.models.integration.github_sync import RepoProjectMapping
from plane.services.github.client import GitHubClient, GitHubInstallationUnavailable
from plane.services.github.installations import mapping_installations
from plane.tests.contract.api.test_github_setup_flow import _FakeResponse, second_workspace  # noqa: F401

INSTALLATION_ID = 92001
REPOSITORY_ID = 93001
SUSPENDED_BODY = {"message": "This installation has been suspended"}


class FakeGitHub:
    """Every installation is healthy until a test puts a refusal in `mint`."""

    def __init__(self):
        self.mint = {}  # installation id -> response to its token request
        self.minted = []  # installation ids a token was requested for
        self.api = []  # responses given before the normal ones, in order
        self.calls = []  # (method, path) of every installation API call
        self.branches = {"dev": "base-sha"}
        self.repositories = []

    def post(self, url, **kwargs):
        installation_id = int(re.search(r"/app/installations/(\d+)/access_tokens$", url).group(1))
        self.minted.append(installation_id)
        return self.mint.get(installation_id) or _FakeResponse(201, {"token": f"token-{installation_id}"})

    def request(self, method, url, json=None, **kwargs):
        path = url.removeprefix("https://api.github.com")
        self.calls.append((method, path))
        if self.api:
            response = self.api.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        if path == "/installation/repositories":
            return _FakeResponse(200, {"repositories": self.repositories})
        if method == "POST" and path.endswith("/git/refs"):
            return _FakeResponse(201, {"object": {"sha": json["sha"]}})
        sha = self.branches.get(path.partition("/git/ref/heads/")[2])
        return _FakeResponse(200, {"object": {"sha": sha}}) if sha else _FakeResponse(404)


@pytest.fixture(autouse=True)
def github():
    fake = FakeGitHub()
    cache.clear()
    with (
        patch.object(GitHubClient, "_app_jwt", return_value="fake-jwt"),
        patch("plane.services.github.client.requests.post", side_effect=fake.post),
        patch("plane.services.github.client.requests.request", side_effect=fake.request),
    ):
        yield fake
    cache.clear()


def _project(workspace, user, identifier="TP"):
    project = Project.objects.create(name=identifier, identifier=identifier, workspace=workspace, created_by=user)
    ProjectMember.objects.create(workspace=workspace, project=project, member=user, role=20)
    return project


@pytest.fixture
def project(db, workspace, create_user):
    return _project(workspace, create_user)


@pytest.fixture
def issue(project, create_user):
    return Issue.objects.create(name="Item", project=project, workspace=project.workspace, created_by=create_user)


@pytest.fixture
def installation(workspace):
    return GithubAppInstallation.objects.create(
        workspace=workspace, installation_id=INSTALLATION_ID, account_login="acme"
    )


@pytest.fixture
def repository(installation):
    return GithubEnabledRepository.objects.create(
        installation=installation, github_repository_id=REPOSITORY_ID, full_name="acme/widgets"
    )


def _map(project, repository, **kwargs):
    return RepoProjectMapping.objects.create(
        project=project,
        repository=repository,
        github_installation_id=repository.installation.installation_id,
        github_repo=repository.full_name,
        **kwargs,
    )


@pytest.fixture
def mapping(project, repository):
    return _map(project, repository, is_default=True, base_branch="dev")


@pytest.fixture
def legacy_mapping(project):
    return RepoProjectMapping.objects.create(
        project=project, github_installation_id=INSTALLATION_ID, github_repo="acme/widgets", base_branch="dev"
    )


def _cache_token(installation_id=INSTALLATION_ID):
    cache.set(f"github:installation_token:{installation_id}", "stale-token", 3000)


@pytest.mark.contract
class TestGitHubClientInstallationUnavailable:
    def _client(self):
        return GitHubClient("app-id", "fake-private-key", INSTALLATION_ID)

    @pytest.mark.parametrize(
        "response, code",
        [
            (_FakeResponse(404), "github_app_not_installed"),
            (_FakeResponse(403, SUSPENDED_BODY), "github_app_suspended"),
            (_FakeResponse(401), "github_app_credentials_rejected"),
        ],
    )
    def test_a_refused_mint_says_why(self, github, response, code):
        github.mint[INSTALLATION_ID] = response
        with pytest.raises(GitHubInstallationUnavailable) as refusal:
            self._client().get_installation_token()
        assert refusal.value.code == code
        # Callers that only know about requests errors keep working.
        assert isinstance(refusal.value, requests.HTTPError)

    @pytest.mark.parametrize(
        "response",
        [
            _FakeResponse(403, headers={"Retry-After": "60"}),
            _FakeResponse(403, headers={"X-RateLimit-Remaining": "0"}),
            _FakeResponse(500),
        ],
    )
    def test_a_rate_limited_or_failed_mint_is_a_plain_http_error(self, github, response):
        github.mint[INSTALLATION_ID] = response
        with pytest.raises(requests.HTTPError) as error:
            self._client().get_installation_token()
        assert not isinstance(error.value, GitHubInstallationUnavailable)

    def test_a_cached_token_of_a_suspended_installation(self, github):
        _cache_token()
        github.api = [_FakeResponse(403, SUSPENDED_BODY)]
        with pytest.raises(GitHubInstallationUnavailable) as refusal:
            self._client().get_branch_sha("acme", "widgets", "dev")
        assert refusal.value.code == "github_app_suspended"

    def test_an_ordinary_403_is_a_plain_http_error(self, github):
        _cache_token()
        github.api = [_FakeResponse(403, {"message": "Resource not accessible by integration"})]
        with pytest.raises(requests.HTTPError) as error:
            self._client().get_branch_sha("acme", "widgets", "dev")
        assert not isinstance(error.value, GitHubInstallationUnavailable)

    def test_a_cached_token_of_an_uninstalled_app_ends_in_the_mints_404(self, github):
        _cache_token()
        github.api = [_FakeResponse(401)]
        github.mint[INSTALLATION_ID] = _FakeResponse(404)
        with pytest.raises(GitHubInstallationUnavailable) as refusal:
            self._client().get_branch_sha("acme", "widgets", "dev")
        assert refusal.value.code == "github_app_not_installed"
        assert len(github.calls) == 1
        assert github.minted == [INSTALLATION_ID]


NOW = timezone.now()


@pytest.mark.contract
@pytest.mark.django_db
class TestMappingInstallations:
    @pytest.mark.parametrize("kind", ["mapping", "legacy_mapping"])
    @pytest.mark.parametrize(
        "state, code",
        [
            ({}, None),
            ({"is_active": False, "suspended_at": NOW}, "github_app_suspended"),
            ({"is_active": False}, "github_app_not_installed"),
            # What the uninstall webhook leaves behind.
            ({"is_active": False, "suspended_at": NOW, "deleted_at": NOW}, "github_app_not_installed"),
        ],
    )
    def test_the_installation_row_decides(self, request, installation, kind, state, code):
        mapping = request.getfixturevalue(kind)
        GithubAppInstallation.all_objects.filter(pk=installation.pk).update(**state)
        mapping = RepoProjectMapping.objects.get(pk=mapping.pk)
        assert mapping_installations([mapping]) == {mapping.id: (installation, code)}

    def test_a_legacy_mapping_without_a_row_is_left_to_github(self, legacy_mapping, second_workspace):  # noqa: F811
        # The other workspace's history with the same installation says nothing here.
        GithubAppInstallation.objects.create(
            workspace=second_workspace,
            installation_id=INSTALLATION_ID,
            account_login="acme",
            is_active=False,
            deleted_at=NOW,
        )
        assert mapping_installations([legacy_mapping]) == {legacy_mapping.id: (None, None)}

    def test_a_legacy_mapping_takes_the_live_row_else_the_one_deleted_last(self, legacy_mapping, workspace):
        def row(**kwargs):
            return GithubAppInstallation.objects.create(
                workspace=workspace, installation_id=INSTALLATION_ID, account_login="acme", **kwargs
            )

        last = row(is_active=False, deleted_at=NOW)
        row(is_active=False, deleted_at=NOW - timedelta(days=1))
        assert mapping_installations([legacy_mapping])[legacy_mapping.id] == (last, "github_app_not_installed")

        live = row()
        row(is_active=False, deleted_at=NOW + timedelta(days=1))
        assert mapping_installations([legacy_mapping])[legacy_mapping.id] == (live, None)

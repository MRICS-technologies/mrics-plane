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
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from plane.db.models import Issue, Project, ProjectMember, ProjectTeam, Team
from plane.db.models.integration.github_app import GithubAppInstallation, GithubEnabledRepository
from plane.db.models.integration.github_sync import IssueGitLink, ProjectTeamRepository, RepoProjectMapping
from plane.license.models import InstanceConfiguration
from plane.services.github import setup_state
from plane.services.github.client import GitHubClient, GitHubInstallationUnavailable
from plane.services.github.installations import (
    mapping_installations,
    mark_uninstalled,
    rebind_repositories,
    soft_delete_installations,
)
from plane.tests.contract.api.test_github_setup_flow import (  # noqa: F401
    SETUP_CALLBACK_URL,
    _available_repos_url,
    _fake_installation_payload,
    _FakeResponse,
    _install_url,
    _repositories_url,
    second_workspace,
)
from plane.tests.contract.api.test_github_sync import (
    _configure_webhook_app,
    _create_branch_url,
    _mappings_url,
    _post_signed_webhook,
    _post_signed_webhook_event,
    _pull_request_payload,
)

APP_ID = "123456"  # What `_configure_webhook_app` stores.
INSTALLATION_ID = 92001
NEW_INSTALLATION_ID = 92002
REPOSITORY_ID = 93001
SUSPENDED_BODY = {"message": "This installation has been suspended"}

NOT_INSTALLED = {
    "error": "The GitHub app is no longer installed on acme. Reconnect it in Workspace settings → GitHub.",
    "code": "github_app_not_installed",
}
SUSPENDED = {
    "error": "The GitHub app is suspended on acme. "
    "Unsuspend it in that account's GitHub settings, under Installed GitHub Apps.",
    "code": "github_app_suspended",
}
NO_REPOSITORY_ACCESS = {
    "error": "The GitHub app is connected to acme-new but has no access to acme/widgets. "
    "Give it access on GitHub, then open the repository list in Workspace settings → GitHub. "
    "If the repository belongs to another account, remove it in Project settings → GitHub.",
    "code": "github_app_no_repository_access",
}
OUTDATED = {
    "error": "acme/widgets is attached through an earlier installation of the GitHub app. "
    "Remove it in Project settings → GitHub, then attach it again if it is missing.",
    "code": "github_repository_outdated",
}
CREDENTIALS_REJECTED = {
    "error": "GitHub rejected this server's GitHub App credentials. "
    "Ask your instance admin to check the GitHub App settings.",
    "code": "github_app_credentials_rejected",
}

# The `github` fixture patches it. What `_configure_webhook_app` stores is no
# private key at all, so the real method fails on it.
REAL_APP_JWT = GitHubClient._app_jwt


class FakeGitHub:
    """Every installation is healthy until a test puts a refusal in `mint`."""

    def __init__(self):
        self.app = _FakeResponse(200, {"id": int(APP_ID), "client_id": "Iv1.client"})  # `GET /app`
        self.installation = _FakeResponse(200, _fake_installation_payload(APP_ID))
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

    def get(self, url, **kwargs):
        if url.endswith("/app"):
            assert url == "https://api.github.com/app"
            assert kwargs.get("allow_redirects") is False
            if isinstance(self.app, Exception):
                raise self.app
            return self.app
        assert re.search(r"/app/installations/\d+$", url)
        return self.installation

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
        patch("plane.services.github.client.requests.get", side_effect=fake.get),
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


def _map_legacy(project, github_repo="acme/widgets", **kwargs):
    return RepoProjectMapping.objects.create(
        project=project,
        github_installation_id=INSTALLATION_ID,
        github_repo=github_repo,
        base_branch="dev",
        **kwargs,
    )


@pytest.fixture
def legacy_mapping(project):
    return _map_legacy(project)


@pytest.fixture
def webhook(db, api_client):
    """Send a signed `installation` event the way GitHub does. Configures the app."""
    secret = _configure_webhook_app()

    def send(action, installation_id=INSTALLATION_ID):
        payload = {"action": action, "installation": {"id": installation_id}}
        response = _post_signed_webhook_event(
            api_client, payload, secret, f"{action}-{installation_id}", "installation"
        )
        assert response.status_code == 200

    return send


def _listed_connections(client, project):
    """{repository name: is_connected} as the mapping list answers."""
    response = client.get(_mappings_url(project.workspace.slug, project.id))
    assert response.status_code == 200
    return {item["github_repo"]: item["is_connected"] for item in response.data}


def _web_page():
    response = requests.Response()
    response.status_code = 200
    response._content = b"<!doctype html><title>GitHub</title>"
    return response


def _cache_token(installation_id=INSTALLATION_ID):
    cache.set(f"github:installation_token:{installation_id}", "stale-token", 3000)


@pytest.mark.contract
class TestGitHubClientInstallationUnavailable:
    def _client(self, app_id=APP_ID):
        return GitHubClient(app_id, "fake-private-key", INSTALLATION_ID)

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

    def test_a_rejected_app_jwt_is_not_used_again(self, github):
        cache.set(f"github:app_jwt:{APP_ID}", "jwt-of-the-old-key", 480)
        github.mint[INSTALLATION_ID] = _FakeResponse(401)
        with patch.object(GitHubClient, "_app_jwt", REAL_APP_JWT), pytest.raises(GitHubInstallationUnavailable):
            self._client().get_installation_token()
        assert github.minted == [INSTALLATION_ID]
        assert cache.get(f"github:app_jwt:{APP_ID}") is None

    def test_an_app_jwt_rejected_in_the_setup_callback_is_not_used_again(self, github):
        cache.set(f"github:app_jwt:{APP_ID}", "jwt-of-the-old-key", 480)
        github.installation = _FakeResponse(401)
        with patch.object(GitHubClient, "_app_jwt", REAL_APP_JWT), pytest.raises(requests.HTTPError):
            self._client().get_installation(INSTALLATION_ID)
        assert cache.get(f"github:app_jwt:{APP_ID}") is None

    @pytest.mark.parametrize("app_id", [APP_ID, "Iv1.client"])
    def test_an_app_configured_by_either_id_is_ours(self, github, app_id):
        github.mint[INSTALLATION_ID] = _FakeResponse(404)
        with pytest.raises(GitHubInstallationUnavailable) as refusal:
            self._client(app_id).get_installation_token()
        assert refusal.value.code == "github_app_not_installed"

    @pytest.mark.parametrize(
        "response",
        [
            _FakeResponse(403, headers={"Retry-After": "60"}),
            _FakeResponse(403, headers={"X-RateLimit-Remaining": "0"}),
            _FakeResponse(403, {"message": "Forbidden"}),
            _FakeResponse(500),
        ],
    )
    def test_a_rate_limited_or_failed_mint_is_a_plain_http_error(self, github, response):
        github.mint[INSTALLATION_ID] = response
        with pytest.raises(requests.HTTPError) as error:
            self._client().get_installation_token()
        assert not isinstance(error.value, GitHubInstallationUnavailable)

    @pytest.mark.parametrize("kind", ["no key", "public", "encrypted"])
    def test_an_unusable_private_key_counts_as_rejected_credentials(self, kind):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = serialization.Encoding.PEM
        private_key = {
            "no key": b"fake-private-key",
            "public": key.public_key().public_bytes(pem, serialization.PublicFormat.SubjectPublicKeyInfo),
            "encrypted": key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.BestAvailableEncryption(b"secret")
            ),
        }[kind].decode()
        with pytest.raises(GitHubInstallationUnavailable) as refusal:
            REAL_APP_JWT(GitHubClient(APP_ID, private_key, INSTALLATION_ID))
        assert refusal.value.code == "github_app_credentials_rejected"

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

    def test_a_row_that_moved_to_another_workspace_counts_as_not_installed(
        self,
        github,
        session_client,
        webhook,
        project,
        issue,
        mapping,
        installation,
        second_workspace,  # noqa: F811
    ):
        # Disconnected here, then the same installation connected over there.
        GithubAppInstallation.objects.filter(pk=installation.pk).update(workspace=second_workspace)
        url = _create_branch_url(project.workspace.slug, project.id, issue.id)
        response = session_client.post(url, {"branch_name": "feature/tp-1"}, format="json")
        assert (response.status_code, response.data) == (409, NOT_INSTALLED)
        assert github.minted == github.calls == []
        assert _listed_connections(session_client, project) == {"acme/widgets": False}
        assert GithubAppInstallation.objects.get().is_active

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


@pytest.mark.contract
@pytest.mark.django_db
class TestCreateBranchWithoutInstallation:
    @pytest.fixture(autouse=True)
    def _setup(self, session_client, webhook, issue):
        self.client = session_client
        self.issue = issue

    def _create(self, branch_name="feature/tp-1"):
        project = self.issue.project
        return self.client.post(
            _create_branch_url(project.workspace.slug, project.id, self.issue.id),
            {"branch_name": branch_name},
            format="json",
        )

    def _assert_refused(self, status_code, data):
        response = self._create()
        assert (response.status_code, response.data) == (status_code, data)
        assert not IssueGitLink.all_objects.exists()

    @pytest.mark.parametrize("kind", ["mapping", "legacy_mapping"])
    def test_uninstalled(self, request, github, webhook, installation, kind):
        request.getfixturevalue(kind)
        webhook("deleted")
        self._assert_refused(409, NOT_INSTALLED)
        assert github.minted == github.calls == []

    def test_a_linked_branch_still_answers_after_the_uninstall(self, webhook, mapping):
        assert self._create().status_code == 201
        webhook("deleted")
        response = self._create()
        assert response.status_code == 200
        assert response.data["linked_existing"] is True

    def test_suspended_until_unsuspended(self, github, webhook, mapping):
        webhook("suspend")
        self._assert_refused(409, SUSPENDED)
        assert github.minted == github.calls == []

        webhook("unsuspend")
        assert self._create().status_code == 201

    def test_the_installation_row_names_the_installation(self, github, mapping):
        RepoProjectMapping.objects.filter(pk=mapping.pk).update(github_installation_id=1)
        assert self._create().status_code == 201
        assert github.minted == [INSTALLATION_ID]

    @pytest.mark.parametrize(
        "mint, data",
        [
            (_FakeResponse(404), NOT_INSTALLED),
            (_FakeResponse(403, SUSPENDED_BODY), SUSPENDED),
            (_FakeResponse(401), CREDENTIALS_REJECTED),
        ],
    )
    def test_github_refuses_the_mint(self, github, mapping, mint, data):
        github.mint[INSTALLATION_ID] = mint
        self._assert_refused(409, data)

    def test_a_legacy_mapping_without_a_row_is_named_after_its_owner(self, github, legacy_mapping):
        github.mint[INSTALLATION_ID] = _FakeResponse(404)
        self._assert_refused(409, NOT_INSTALLED)

    @staticmethod
    def _replacement(workspace, full_name="acme/widgets"):
        """Another installation, with the same repository enabled."""
        installation = GithubAppInstallation.objects.create(
            workspace=workspace, installation_id=NEW_INSTALLATION_ID, account_login="acme-new"
        )
        return GithubEnabledRepository.objects.create(
            installation=installation, github_repository_id=REPOSITORY_ID, full_name=full_name
        )

    @pytest.mark.parametrize("reported_by", ["webhook", "github"])
    def test_the_active_installation_has_no_access(
        self, github, webhook, workspace, installation, mapping, reported_by
    ):
        self._replacement(workspace)
        if reported_by == "webhook":
            webhook("deleted")
        else:
            github.mint[INSTALLATION_ID] = _FakeResponse(404)
        self._assert_refused(409, NO_REPOSITORY_ACCESS)
        assert GithubAppInstallation.objects.get().installation_id == NEW_INSTALLATION_ID

    def test_the_active_installation_is_on_another_account(self, webhook, workspace, mapping):
        webhook("deleted")
        GithubAppInstallation.objects.create(
            workspace=workspace, installation_id=NEW_INSTALLATION_ID, account_login="other-org"
        )
        error = NO_REPOSITORY_ACCESS["error"].replace("acme-new", "other-org")
        self._assert_refused(409, {**NO_REPOSITORY_ACCESS, "error": error})

        # `other-org` can never get access to it, removing it is what works.
        url = _mappings_url(workspace.slug, mapping.project_id)
        assert self.client.delete(f"{url}{mapping.id}/").status_code == 204
        self._assert_refused(422, {"error": "No GitHub repository mapping configured for this project"})

    @pytest.mark.parametrize("reported_by", ["webhook", "github"])
    def test_a_legacy_mapping_has_to_be_attached_again(self, request, github, workspace, legacy_mapping, reported_by):
        if reported_by == "webhook":
            request.getfixturevalue("installation")
            request.getfixturevalue("webhook")("deleted")
        else:
            github.mint[INSTALLATION_ID] = _FakeResponse(404)
        repository = self._replacement(workspace)
        self._assert_refused(409, OUTDATED)

        # The message's advice works.
        url = _mappings_url(workspace.slug, legacy_mapping.project_id)
        body = {"repository_id": str(repository.id), "base_branch": "dev"}
        assert self.client.post(url, body, format="json").status_code == 409
        assert self.client.delete(f"{url}{legacy_mapping.id}/").status_code == 204
        assert self.client.post(url, body, format="json").status_code == 201
        github.minted.clear()
        assert self._create().status_code == 201
        assert github.minted == [NEW_INSTALLATION_ID]

    def test_a_repository_attached_again_leaves_an_outdated_mapping(self, webhook, workspace, project, mapping):
        webhook("deleted")
        # Renamed on GitHub in between: a project cannot have one name twice.
        _map(project, self._replacement(workspace, "acme/renamed"), is_default=False)
        self._assert_refused(409, OUTDATED)

    def test_a_row_that_moved_away_never_comes_back(self, workspace, second_workspace, installation, mapping):  # noqa: F811
        GithubAppInstallation.objects.filter(pk=installation.pk).update(workspace=second_workspace)
        self._replacement(workspace)
        self._assert_refused(409, OUTDATED)

    def test_only_an_active_installation_of_the_workspace_counts(
        self,
        webhook,
        workspace,
        second_workspace,  # noqa: F811
        mapping,
    ):
        webhook("deleted")
        self._replacement(second_workspace)
        self._assert_refused(409, NOT_INSTALLED)
        GithubAppInstallation.objects.update(workspace=workspace, is_active=False, suspended_at=NOW)
        self._assert_refused(409, NOT_INSTALLED)

    def test_a_cached_token_of_a_suspended_installation(self, github, mapping):
        _cache_token()
        github.api = [_FakeResponse(403, SUSPENDED_BODY)]
        self._assert_refused(409, SUSPENDED)

    @pytest.mark.parametrize(
        "failure",
        [
            {"mint": {INSTALLATION_ID: _FakeResponse(403, headers={"Retry-After": "60"})}},
            {"mint": {INSTALLATION_ID: _FakeResponse(500)}},
            {"api": [_FakeResponse(502)]},
            {"api": [requests.ConnectionError("no route")]},
            # The branch lookups pass, creating the branch fails.
            {"api": [_FakeResponse(404), _FakeResponse(200, {"object": {"sha": "base-sha"}}), _FakeResponse(503)]},
        ],
        ids=["mint-rate-limit", "mint-500", "api-502", "no-connection", "create-503"],
    )
    def test_github_fails(self, github, mapping, failure):
        github.mint = failure.get("mint", {})
        github.api = list(failure.get("api", []))
        self._assert_refused(502, {"error": "GitHub could not complete this request. Please try again."})

    def test_a_trailing_slash_in_the_base_urls(self, github, mapping):
        for key, url in (("GITHUB_BASE_URL", "https://api.github.com/"), ("HTML_BASE_URL", "https://github.com/")):
            InstanceConfiguration.objects.create(key=f"GITHUB_APP_{key}", value=url, category="GITHUB_APP")
        response = self._create()
        assert response.data["url"] == "https://github.com/acme/widgets/tree/feature/tp-1"
        assert github.calls[-1] == ("POST", "/repos/acme/widgets/git/refs")

    def test_the_base_branch_is_missing(self, github, mapping):
        github.branches = {}
        error = "Base branch 'dev' not found in acme/widgets, or the GitHub app has no access to this repository"
        self._assert_refused(409, {"error": error})


NEVER_CONNECTED = {"error": "No active GitHub installation for this workspace."}


@pytest.mark.contract
@pytest.mark.django_db
class TestRepositoryPickerWithoutInstallation:
    @pytest.fixture(autouse=True, params=["available-repositories", "bulk-save"])
    def _setup(self, request, session_client, webhook, workspace):
        def call():
            if request.param == "available-repositories":
                return session_client.get(_available_repos_url(workspace.slug))
            item = {"github_repository_id": REPOSITORY_ID, "full_name": "acme/widgets", "is_enabled": True}
            return session_client.post(_repositories_url(workspace.slug), [item], format="json")

        self.call = call

    def _assert_refused(self, status_code, data):
        response = self.call()
        assert (response.status_code, response.data) == (status_code, data)

    def test_never_connected(self, github):
        self._assert_refused(422, NEVER_CONNECTED)

    @pytest.mark.parametrize("action, data", [("deleted", NOT_INSTALLED), ("suspend", SUSPENDED)])
    def test_uninstalled_or_suspended(self, github, webhook, installation, action, data):
        webhook(action)
        self._assert_refused(409, data)
        assert github.minted == github.calls == []

    def test_the_live_row_is_the_one_to_talk_about(self, webhook, installation, workspace):
        webhook("suspend")
        GithubAppInstallation.objects.create(
            workspace=workspace, installation_id=1, account_login="former", is_active=False, deleted_at=timezone.now()
        )
        self._assert_refused(409, SUSPENDED)

    def test_without_a_live_row_the_last_one_deleted_counts(self, webhook, installation, workspace):
        GithubAppInstallation.objects.create(
            workspace=workspace, installation_id=1, account_login="former", is_active=False, deleted_at=NOW
        )
        webhook("deleted")
        self._assert_refused(409, NOT_INSTALLED)

    @pytest.mark.parametrize(
        "mint, data",
        [
            (_FakeResponse(404), NOT_INSTALLED),
            (_FakeResponse(403, SUSPENDED_BODY), SUSPENDED),
            (_FakeResponse(401), CREDENTIALS_REJECTED),
        ],
    )
    def test_github_refuses_the_mint(self, github, installation, mint, data):
        github.mint[INSTALLATION_ID] = mint
        self._assert_refused(409, data)

    def test_github_fails(self, github, installation):
        github.mint[INSTALLATION_ID] = _FakeResponse(403, headers={"Retry-After": "60"})
        self._assert_refused(502, {"error": "github_unavailable", "detail": "Could not reach GitHub. Please retry."})


@pytest.mark.contract
@pytest.mark.django_db
def test_enabling_a_single_repository_without_installation_is_unchanged(session_client, webhook, installation):
    webhook("deleted")
    response = session_client.post(
        _repositories_url(installation.workspace.slug),
        {"github_repository_id": REPOSITORY_ID, "full_name": "acme/widgets"},
        format="json",
    )
    assert (response.status_code, response.data) == (422, NEVER_CONNECTED)


@pytest.mark.contract
@pytest.mark.django_db
class TestGitHubsAnswerUpdatesTheInstallation:
    """GitHub never retries a delivery: its 404 stands in for a lost `deleted`."""

    @pytest.fixture(autouse=True, params=["create-branch", "available-repositories", "bulk-save"])
    def _setup(self, request, session_client, webhook, workspace, project, issue, mapping):
        def call():
            if request.param == "create-branch":
                url = _create_branch_url(workspace.slug, project.id, issue.id)
                return session_client.post(url, {"branch_name": "feature/tp-1"}, format="json")
            if request.param == "available-repositories":
                return session_client.get(_available_repos_url(workspace.slug))
            item = {"github_repository_id": REPOSITORY_ID, "full_name": "acme/widgets", "is_enabled": True}
            return session_client.post(_repositories_url(workspace.slug), [item], format="json")

        self.call = call

    @pytest.mark.parametrize("cached_token", [False, True])
    def test_not_installed_deletes_the_installation_row_only(
        self, github, session_client, webhook, project, repository, mapping, cached_token, caplog
    ):
        if cached_token:
            _cache_token()
            github.api = [_FakeResponse(401)]
        github.mint[INSTALLATION_ID] = _FakeResponse(404)
        assert self.call().data == NOT_INSTALLED
        assert self._marked(caplog) == [f"GitHub no longer knows installation {INSTALLATION_ID} on acme"]

        assert not GithubAppInstallation.objects.exists()
        installation = GithubAppInstallation.all_objects.get()
        assert installation.is_active is False
        assert installation.suspended_at and installation.deleted_at
        assert GithubEnabledRepository.objects.get() == repository
        assert RepoProjectMapping.objects.get() == mapping
        assert _listed_connections(session_client, project) == {"acme/widgets": False}

        # From here on nobody asks GitHub, and a late delivery changes nothing.
        github.minted.clear()
        assert self.call().data == NOT_INSTALLED
        assert github.minted == []
        webhook("deleted")
        assert GithubAppInstallation.all_objects.get().deleted_at == installation.deleted_at
        assert len(self._marked(caplog)) == 1

    @pytest.mark.parametrize(
        "app",
        [
            _FakeResponse(404),
            _FakeResponse(301, headers={"Location": "https://api.github.com/app"}),
            _FakeResponse(200, {"id": 1}),
            _FakeResponse(200, [{"id": int(APP_ID)}]),
            _web_page(),
        ],
        ids=["404", "redirect", "another-app", "no-object", "web-page"],
    )
    def test_a_404_from_a_wrong_api_base_url_leaves_the_row_alone(self, github, installation, app):
        github.mint[INSTALLATION_ID] = _FakeResponse(404)
        github.app = app
        assert self.call().data == CREDENTIALS_REJECTED
        self._assert_untouched(installation)

    def test_a_404_that_cannot_be_confirmed_leaves_the_row_alone(self, github, installation):
        github.mint[INSTALLATION_ID] = _FakeResponse(404)
        github.app = requests.ConnectionError("no route")
        assert self.call().status_code == 502
        self._assert_untouched(installation)

    @pytest.mark.parametrize(
        "mint, status_code",
        [
            (_FakeResponse(403, SUSPENDED_BODY), 409),
            (_FakeResponse(403, headers={"Retry-After": "60"}), 502),
            (_FakeResponse(403, {"message": "Forbidden"}), 502),
            (_FakeResponse(401), 409),
            (_FakeResponse(500), 502),
        ],
        ids=["suspended", "rate-limit", "forbidden", "credentials", "500"],
    )
    def test_any_other_refusal_leaves_the_row_alone(self, github, installation, mint, status_code):
        github.mint[INSTALLATION_ID] = mint
        assert self.call().status_code == status_code
        self._assert_untouched(installation)

    def test_a_broken_private_key_leaves_the_row_alone(self, github, installation):
        with patch.object(GitHubClient, "_app_jwt", REAL_APP_JWT):
            response = self.call()
        assert (response.status_code, response.data) == (409, CREDENTIALS_REJECTED)
        assert github.minted == []
        self._assert_untouched(installation)

    @staticmethod
    def _marked(caplog):
        messages = [record.getMessage() for record in caplog.records if record.name == "plane.api"]
        return [message.partition(": ")[0] for message in messages if message.endswith("marked as uninstalled")]

    @staticmethod
    def _assert_untouched(installation):
        row = GithubAppInstallation.objects.get()
        assert (row.is_active, row.suspended_at) == (True, None)
        assert row.updated_at == installation.updated_at


def _github_repo(repository_id=REPOSITORY_ID, full_name="acme/widgets"):
    return {
        "id": repository_id,
        "full_name": full_name,
        "private": True,
        "default_branch": "main",
        "html_url": f"https://github.com/{full_name}",
    }


@pytest.mark.contract
@pytest.mark.django_db
class TestReinstall:
    @pytest.fixture(autouse=True)
    def _setup(self, github, session_client, webhook, workspace, create_user):
        self.github = github
        self.client = session_client
        self.webhook = webhook
        self.workspace = workspace
        self.user = create_user

    def _callback(self, outcome):
        state = setup_state.issue("install", workspace_id=str(self.workspace.id), user_id=str(self.user.id))
        response = self.client.get(SETUP_CALLBACK_URL, {"installation_id": NEW_INSTALLATION_ID, "state": state})
        assert response.status_code == 302
        assert response["Location"].endswith(f"/{self.workspace.slug}/settings/github/?github={outcome}")

    def _reinstall(self, *repositories, list_fails=False):
        """Uninstall and install again, both the way GitHub reports them."""
        self.webhook("deleted")
        self.github.repositories = list(repositories)
        self.github.mint = {NEW_INSTALLATION_ID: _FakeResponse(500)} if list_fails else {}
        self._callback("connected")
        self.github.mint = {}
        self.github.minted.clear()
        cache.clear()
        return GithubAppInstallation.objects.get(workspace=self.workspace)

    def _open_picker(self):
        response = self.client.get(_available_repos_url(self.workspace.slug))
        assert response.status_code == 200
        return {repo["full_name"]: repo["is_enabled"] for repo in response.data}

    def _enable(self, repository_id=REPOSITORY_ID, full_name="acme/widgets"):
        item = {"github_repository_id": repository_id, "full_name": full_name, "is_enabled": True}
        response = self.client.post(_repositories_url(self.workspace.slug), [item], format="json")
        assert response.status_code == 200
        return GithubEnabledRepository.objects.get(pk=response.data[0]["id"])

    @staticmethod
    def _connection(mapping):
        """(repository id, installation id by the row, by the copy, error code)"""
        mapping = RepoProjectMapping.objects.get(pk=mapping.pk)
        _, code = mapping_installations([mapping])[mapping.id]
        installation = mapping.repository.installation
        return mapping.repository_id, installation.installation_id, mapping.github_installation_id, code

    def test_repository_and_mapping_move_to_the_new_installation(self, project, issue, repository, mapping):
        team = Team.objects.create(name="Web", workspace=self.workspace)
        ProjectTeam.objects.create(project=project, team=team)
        ProjectTeamRepository.objects.create(project=project, team=team, mapping=mapping)

        # Renamed on GitHub in the meantime: matched by id, not by name.
        new = self._reinstall(_github_repo(full_name="acme/renamed"))

        assert self._connection(mapping) == (repository.id, NEW_INSTALLATION_ID, NEW_INSTALLATION_ID, None)
        repository.refresh_from_db()
        assert repository.installation == new
        assert (repository.full_name, repository.private, repository.default_branch, repository.html_url) == (
            "acme/renamed",
            True,
            "main",
            "https://github.com/acme/renamed",
        )
        # What the project set up stays as it was.
        mapping.refresh_from_db()
        assert (mapping.github_repo, mapping.base_branch, mapping.is_default) == ("acme/widgets", "dev", True)
        assert ProjectTeamRepository.objects.get().mapping_id == mapping.id
        assert _listed_connections(self.client, project) == {"acme/widgets": True}

        response = self.client.post(
            _create_branch_url(self.workspace.slug, project.id, issue.id), {"branch_name": "feature/tp-1"}
        )
        assert response.status_code == 201
        assert self.github.minted == [NEW_INSTALLATION_ID]

    def test_a_pull_request_links_to_its_issue_again(self, api_client, issue, repository, mapping):
        new = self._reinstall(_github_repo())
        title = f"TP-{issue.sequence_id} implement"
        payload = _pull_request_payload(new, repository, title=title, head="feature/widgets")
        assert _post_signed_webhook(api_client, payload, _configure_webhook_app(), "pr-17").status_code == 200
        link = IssueGitLink.objects.get()
        assert (link.issue_id, link.kind, link.github_repo, link.pr_number) == (issue.id, "pr", "acme/widgets", 17)

    def test_a_broken_private_key_connects_nothing(self, installation):
        self.webhook("deleted")
        InstanceConfiguration.objects.create(key="GITHUB_APP_SLUG", value="plane", category="GITHUB_APP")
        with patch.object(GitHubClient, "_app_jwt", REAL_APP_JWT):
            response = self.client.post(_install_url(self.workspace.slug))
            assert response.status_code == 200
            self._callback("failed")
        assert not GithubAppInstallation.objects.exists()

    def test_a_first_connect_does_not_list_repositories(self):
        self._reinstall(_github_repo())
        assert self.github.calls == []

    def test_a_reconnect_lists_them_when_something_was_left_behind(self, repository):
        self._reinstall(_github_repo())
        assert self.github.calls == [("GET", "/installation/repositories")]

    def test_a_disabled_repository_stays_disabled(self, repository):
        GithubEnabledRepository.objects.filter(pk=repository.pk).update(is_enabled=False)
        new = self._reinstall(_github_repo())
        repository.refresh_from_db()
        assert (repository.installation, repository.is_enabled) == (new, False)

    def test_a_repository_the_new_installation_cannot_see_stays_disconnected(self, project, installation, mapping):
        private = GithubEnabledRepository.objects.create(
            installation=installation, github_repository_id=2, full_name="acme/private"
        )
        private_mapping = _map(project, private, is_default=False)
        self._reinstall(_github_repo())
        assert self._connection(mapping)[-1] is None
        assert self._connection(private_mapping) == (
            private.id,
            INSTALLATION_ID,
            INSTALLATION_ID,
            "github_app_not_installed",
        )

        assert _listed_connections(self.client, project) == {"acme/widgets": True, "acme/private": False}

        # Granted later: opening the picker picks it up.
        self.github.repositories.append(_github_repo(2, "acme/private"))
        assert self._open_picker() == {"acme/widgets": True, "acme/private": True}
        assert self._connection(private_mapping) == (private.id, NEW_INSTALLATION_ID, NEW_INSTALLATION_ID, None)

    def test_the_picker_makes_up_for_a_failed_callback(self, repository, mapping):
        self._reinstall(_github_repo(), list_fails=True)
        assert self._connection(mapping)[-1] == "github_app_not_installed"

        assert self._open_picker() == {"acme/widgets": True}
        assert self._connection(mapping) == (repository.id, NEW_INSTALLATION_ID, NEW_INSTALLATION_ID, None)

    def test_another_workspaces_rows_are_left_alone(self, repository, second_workspace):  # noqa: F811
        def dead_row(owner_workspace, installation_id):
            installation = GithubAppInstallation.objects.create(
                workspace=owner_workspace,
                installation_id=installation_id,
                account_login="acme",
                is_active=False,
                deleted_at=NOW,
            )
            return GithubEnabledRepository.objects.create(
                installation=installation, github_repository_id=REPOSITORY_ID, full_name="acme/widgets"
            )

        their_project = _project(second_workspace, second_workspace.owner)
        theirs = dead_row(second_workspace, 1)
        # Their project on a row of ours: must not get in through our new installation.
        stray = _map(their_project, dead_row(self.workspace, 2))
        self._reinstall(_github_repo())
        self._open_picker()
        assert GithubEnabledRepository.objects.get(pk=repository.pk).installation.installation_id == NEW_INSTALLATION_ID
        assert GithubEnabledRepository.objects.get(pk=theirs.pk).installation.installation_id == 1
        assert self._connection(stray) == (stray.repository_id, 2, 2, "github_app_not_installed")

    def test_a_repository_enabled_again_takes_over_the_mappings(self, project, repository, mapping):
        self._reinstall(_github_repo(), list_fails=True)
        enabled_again = self._enable()

        assert self._open_picker() == {"acme/widgets": True}
        assert GithubEnabledRepository.objects.get() == enabled_again
        assert GithubEnabledRepository.all_objects.get(pk=repository.pk).deleted_at
        assert RepoProjectMapping.objects.get() == mapping
        assert self._connection(mapping) == (enabled_again.id, NEW_INSTALLATION_ID, NEW_INSTALLATION_ID, None)

    def test_a_project_with_both_mappings_loses_nothing(self, project, repository, mapping):
        other = _map(_project(self.workspace, self.user, "OTHER"), repository)
        self._reinstall(_github_repo(full_name="acme/renamed"), list_fails=True)
        enabled_again = self._enable(full_name="acme/renamed")
        attached_again = _map(project, enabled_again, is_default=False)

        for _ in range(2):  # The second round finds the same leftovers.
            self._open_picker()
            assert self._connection(mapping) == (
                repository.id,
                INSTALLATION_ID,
                INSTALLATION_ID,
                "github_app_not_installed",
            )
            assert self._connection(attached_again)[-1] is None
            assert self._connection(other) == (enabled_again.id, NEW_INSTALLATION_ID, NEW_INSTALLATION_ID, None)
            assert GithubEnabledRepository.objects.filter(pk=repository.pk).exists()

        # Removing the leftover mapping lets the old row go as well.
        RepoProjectMapping.objects.filter(pk=mapping.pk).update(deleted_at=timezone.now())
        self._open_picker()
        assert GithubEnabledRepository.objects.get() == enabled_again

    def test_the_newest_of_several_old_rows_moves(self, repository, mapping):
        older_installation = GithubAppInstallation.objects.create(
            workspace=self.workspace, installation_id=1, account_login="acme", is_active=False, deleted_at=NOW
        )
        older = GithubEnabledRepository.objects.create(
            installation=older_installation, github_repository_id=REPOSITORY_ID, full_name="acme/widgets"
        )
        GithubEnabledRepository.objects.filter(pk=older.pk).update(created_at=NOW - timedelta(days=1))
        older_mapping = _map(_project(self.workspace, self.user, "OLDER"), older)

        self._reinstall(_github_repo())
        assert GithubEnabledRepository.objects.get() == repository
        for each in (mapping, older_mapping):
            assert self._connection(each) == (repository.id, NEW_INSTALLATION_ID, NEW_INSTALLATION_ID, None)

    def test_disconnected_rows_are_not_revived(self, installation, repository, mapping):
        soft_delete_installations([installation])
        self._reinstall(_github_repo())
        assert self._open_picker() == {"acme/widgets": False}
        assert not GithubEnabledRepository.objects.exists()
        assert not RepoProjectMapping.objects.exists()

    def test_a_disconnect_waits_for_a_rebind_before_it_reads(self, installation, mapping):
        with CaptureQueriesContext(connection) as queries:
            soft_delete_installations([installation])
        queries = [query["sql"] for query in queries]
        lock = next(i for i, sql in enumerate(queries) if sql.endswith("FOR UPDATE"))
        assert 'FROM "github_installations"' in queries[lock]
        assert not [sql for sql in queries[:lock] if "repositories" in sql or "mappings" in sql]
        assert [sql for sql in queries[lock:] if "repositories" in sql]

    def test_nothing_moves_to_an_installation_that_died_meanwhile(self, repository, mapping):
        new = self._reinstall(_github_repo(), list_fails=True)
        mark_uninstalled(new)
        rebind_repositories(new, [_github_repo()])
        assert self._connection(mapping)[:2] == (repository.id, INSTALLATION_ID)

    def test_no_lock_without_anything_to_move(self, mapping):
        self._reinstall(_github_repo())
        with CaptureQueriesContext(connection) as queries:
            self._open_picker()
        assert not [query for query in queries if "FOR UPDATE" in query["sql"]]


@pytest.mark.contract
@pytest.mark.django_db
class TestMappingIsConnected:
    @pytest.mark.parametrize("kind", ["mapping", "legacy_mapping"])
    def test_the_list_follows_the_installation(self, request, session_client, webhook, installation, project, kind):
        request.getfixturevalue(kind)
        assert _listed_connections(session_client, project) == {"acme/widgets": True}
        webhook("suspend")
        assert _listed_connections(session_client, project) == {"acme/widgets": False}
        webhook("unsuspend")
        assert _listed_connections(session_client, project) == {"acme/widgets": True}
        webhook("deleted")
        assert _listed_connections(session_client, project) == {"acme/widgets": False}

    def test_attach_and_set_default_answer_it_too(self, session_client, webhook, project, repository):
        url = _mappings_url(project.workspace.slug, project.id)
        attached = session_client.post(url, {"repository_id": str(repository.id)}, format="json")
        assert (attached.status_code, attached.data["is_connected"]) == (201, True)

        webhook("deleted")
        changed = session_client.patch(f"{url}{attached.data['id']}/", {"is_default": True}, format="json")
        assert (changed.status_code, changed.data["is_connected"]) == (200, False)

    def test_the_list_takes_the_same_queries_for_any_number_of_mappings(self, session_client, project, mapping):
        def list_queries():
            with CaptureQueriesContext(connection) as queries:
                _listed_connections(session_client, project)
            return len(queries)

        _map_legacy(project, "legacy/0", is_default=False)
        before = list_queries()
        for number in range(1, 4):
            dead = GithubAppInstallation.objects.create(
                workspace=project.workspace, installation_id=number, account_login="acme", deleted_at=NOW
            )
            row = GithubEnabledRepository.objects.create(
                installation=dead, github_repository_id=number, full_name=f"acme/{number}"
            )
            _map(project, row, is_default=False)
            _map_legacy(project, f"legacy/{number}", is_default=False)
        assert list_queries() == before

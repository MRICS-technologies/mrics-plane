# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Contract tests for a GitHub App installation that is uninstalled, suspended
or refused, and for the reinstall that follows.

GitHub is faked at `requests` level (`FakeGitHub`), so the real client runs:
token mint, token cache and the retry on a 401 included.
"""

import re
from unittest.mock import patch

import pytest
import requests
from django.core.cache import cache

from plane.services.github.client import GitHubClient, GitHubInstallationUnavailable
from plane.tests.contract.api.test_github_setup_flow import _FakeResponse

INSTALLATION_ID = 92001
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

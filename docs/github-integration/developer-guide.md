# Developer guide

This page is for maintainers extending or reviewing the GitHub integration.

## API surface

| Resource                                  | Route                                                                                            |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Public GitHub webhook                     | `POST /api/github/webhook/`                                                                      |
| Instance GitHub App configuration         | `/api/instances/github-app/`                                                                     |
| Workspace installation                    | `/api/workspaces/<workspace-slug>/github/installation/`                                          |
| Workspace repositories                    | `/api/workspaces/<workspace-slug>/github/repositories/`                                          |
| Project repository mappings (list/attach) | `/api/workspaces/<workspace-slug>/projects/<project-id>/github/mappings/`                        |
| Set default / remove a mapping            | `PATCH {"is_default": true}` / `DELETE` on `.../github/mappings/<mapping-id>/`                   |
| Issue Git links                           | `/api/workspaces/<workspace-slug>/projects/<project-id>/issues/<issue-id>/git-links/`            |
| Create issue branch                       | `/api/workspaces/<workspace-slug>/projects/<project-id>/issues/<issue-id>/github/create-branch/` |
| State automation settings (GET/PATCH)     | `/api/workspaces/<workspace-slug>/projects/<project-id>/github/state-automation/`                |
| Workspace teams (list/create)             | `/api/workspaces/<workspace-slug>/teams/`                                                        |
| Rename / delete a team                    | `PATCH` / `DELETE` on `/api/workspaces/<workspace-slug>/teams/<team-id>/`                        |
| Add team members (moves from other teams) | `POST {"member_ids": [...]}` on `/api/workspaces/<workspace-slug>/teams/<team-id>/members/`      |
| Remove a team member                      | `DELETE /api/workspaces/<workspace-slug>/teams/<team-id>/members/<user-id>/`                     |
| Project teams (list/attach)               | `GET` / `POST {"team_id": ...}` on `.../projects/<project-id>/teams/`                            |
| Team leader / detach a team               | `PATCH {"leader_id": ... \| null}` / `DELETE` on `.../projects/<project-id>/teams/<team-id>/`    |
| Team repositories of a project            | `GET .../projects/<project-id>/github/team-repositories/`                                        |
| Set / clear a team's project repository   | `PUT {"mapping_id": "<mapping-id>" \| null}` on `.../github/team-repositories/<team-id>/`        |

The webhook route deliberately has no browser/session authentication; authorization comes from signature validation and the stored GitHub/Plane relationships.
It opts out of DRF's automatic throttling and throttles in `post()` after the signature check: signed deliveries on `GitHubWebhookThrottle` (`GITHUB_WEBHOOK_RATE_LIMIT`), everything else on the anon bucket (see [Webhook rate limit](operations-and-troubleshooting.md#webhook-rate-limit)).

## Data model

- `GithubAppInstallation` represents an active GitHub App installation for a Plane workspace.
- `GithubEnabledRepository` constrains which installation repositories are usable.
- `RepoProjectMapping` authorizes a repository to affect a specific Plane project.
- `IssueGitLink` stores branch and PR links. PR rows include the PR number and GitHub update timestamp.
- `TeamMember` (hard-deleted rows, one live team per workspace member) and `ProjectTeamRepository` (per project and team, the `RepoProjectMapping` its branches go to; one live row per project and team) drive the branch repository preference; the rule lives in `apps/api/plane/services/github/team_repo.py`. A team repository only counts while the team is attached to the project (`ProjectTeam`, see [Project teams](../teams/project-teams.md)).
- `GithubWebhookDelivery` stores only a delivery ID and event name for deduplication. It must never store raw payloads or secrets.
- `GithubStateAutomation` holds one project's [state automation](./state-automation.md) rules (one live row per project); PR links carry `last_review_submitted_at` and `moved_back_by_close` for the review and reopen rules.

### Team repositories per project

- `GET .../github/team-repositories/` (project admins and members) returns every live team attached to the project, by name: `[{"team": {"id", "name", "member_count"}, "mapping_id": "<uuid>" | null}]`. `member_count` counts active workspace members only.
- `PUT .../github/team-repositories/<team-id>/` (project admins) with `{"mapping_id": "<uuid>"}` sets the team's repository, `null` clears it; it returns the same row shape. `400` when `mapping_id` is not a live mapping of this project, `400 {"team_id": ["Attach the team to this project first."]}` for a live team of the workspace that is not attached, `404` for a team that is not live in this workspace.
- Branch creation without `repo`: the requesting user's team row for this project, else the project default. The mapping list adds `default_for_teams` and `is_my_team_default` per mapping, for this project only.
- Rows are hard-deleted by the `PUT` with `null`, and in the same transaction as mapping removal (`RepoProjectMappingViewSet.destroy`), team detach, team delete and `soft_delete_installations` (force disconnect, App ID reset). Deleting a whole project or workspace soft-deletes them through the usual cascade; reads ignore soft-deleted rows. The `PUT` locks the project, team and mapping rows so it cannot land on a row being removed.
- The resolver and the mapping-list hints skip rows whose team is not attached to the project, whose mapping or team is soft-deleted, or whose mapping's repository is disabled, soft-deleted, or on a soft-deleted or inactive installation; legacy mappings without a repository row stay usable. For attached teams, `GET .../team-repositories/` still returns a row whose repository is disabled or whose installation is gone, so admins see the saved choice; teams that are not attached are not listed at all.

### When GitHub refuses the installation

- `create-branch/`, `available-repositories/` and the bulk `POST .../github/repositories/` answer `409 {"error", "code"}` with `code` `github_app_not_installed`, `github_app_suspended` or `github_app_credentials_rejected`. Other GitHub failures are a `502` without a `code`; that includes a `403` whose text does not say "suspended".
- When the installation is gone but the workspace has another, active one, `create-branch/` answers `github_app_no_repository_access` (the active one cannot see the repository) or `github_repository_outdated` (the mapping can only be removed and attached again) instead of `github_app_not_installed`.
- A `404` for the installation token is confirmed with `GET /app` before the installation row is soft-deleted. If GitHub does not answer that for our app id, the API base URL or the app id is wrong: `github_app_credentials_rejected`, and the row stays. A private key that cannot sign gets the same code.
- A missing base branch is a `409` with only an `error`: `Base branch '<branch>' not found in <repo>, or the GitHub app has no access to this repository`.
- `is_connected` on a repository mapping comes from the stored installation row, without a call to GitHub. The rules, and the takeover after a reinstall, live in `apps/api/plane/services/github/installations.py`.

## Code map

| Concern                           | Location                                                    |
| --------------------------------- | ----------------------------------------------------------- |
| Route definitions                 | `apps/api/plane/app/urls/github_sync.py`                    |
| Webhook validation and processing | `apps/api/plane/app/views/github_sync.py`                   |
| Link and mapping models           | `apps/api/plane/db/models/integration/github_sync.py`       |
| Instance GitHub App routes        | `apps/api/plane/license/urls.py`                            |
| Contract tests                    | `apps/api/plane/tests/contract/api/test_github_sync.py`     |
| Team repository per project       | `apps/api/plane/services/github/team_repo.py`               |
| State automation rules and apply  | `apps/api/plane/services/github/state_automation.py`        |
| Review copy task                  | `apps/api/plane/bgtasks/github_review_task.py`              |
| Team endpoints                    | `apps/api/plane/app/views/workspace/team.py`                |
| Project team endpoints            | `apps/api/plane/app/views/project/team.py`                  |
| Project membership sync           | `apps/api/plane/services/teams/project_sync.py`             |
| Team contract tests               | `apps/api/plane/tests/contract/api/test_workspace_teams.py` |
| Hosted test workflow              | `.github/workflows/test-github-app-configuration.yml`       |

## Focused hosted test

The repository includes a reproducible PostgreSQL 16 + Redis 7 contract gate. Run it from GitHub Actions when the local environment does not provide those services:

```bash
gh workflow run test-github-app-configuration.yml \
  --repo MRICS-technologies/mrics-plane \
  --ref mrics/dev
```

The workflow executes:

```text
plane/tests/contract/api/test_github_app_configuration.py
plane/tests/contract/api/test_github_sync.py
plane/tests/contract/api/test_github_workspace_installation_models.py
plane/tests/contract/api/test_github_s2_mapping_api.py
plane/tests/contract/api/test_github_setup_flow.py
plane/tests/contract/api/test_workspace_teams.py
plane/tests/contract/api/test_github_state_automation.py
plane/tests/unit/services/test_github_state_automation_engine.py
```

## Change rules

- Preserve raw-body HMAC verification and constant-time comparison.
- Treat missing/unrecognized webhook input as non-side-effecting.
- Keep webhook bodies, signatures, private keys, client secrets, and webhook secrets out of logs and test fixtures.
- Keep PR identity workspace-scoped and retain transaction boundaries around delivery dedupe/upserts.
- Extend contract coverage for every new event action or correlation strategy.
- State automation rules live only in `decide_transition` (pure, unit-tested per case); change them there and keep the case-numbered tests in step with [state-automation.md](./state-automation.md).

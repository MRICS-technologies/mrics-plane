# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""The life of a GitHub installation row and of everything under it.

Never call ``.delete()`` on these models: ``SoftDeleteModel.delete()``
dispatches the ``soft_delete_related_objects`` Celery cascade
(`plane/db/mixins.py:78`), which is unrelated to and far broader than what is
needed here. Every row is soft-deleted with a raw ``.update()`` instead.
"""

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from plane.db.models import Project
from plane.db.models.integration.github_app import GithubAppInstallation, GithubEnabledRepository
from plane.db.models.integration.github_sync import IssueGitLink, ProjectTeamRepository, RepoProjectMapping
from plane.services.github.client import GITHUB_APP_NOT_INSTALLED, GITHUB_APP_SUSPENDED

GITHUB_APP_NO_REPOSITORY_ACCESS = "github_app_no_repository_access"
GITHUB_REPOSITORY_OUTDATED = "github_repository_outdated"


def installation_error(installation):
    """Why `installation` cannot be used (a `GITHUB_APP_*` code), or None."""
    # `deleted_at` first: the uninstall webhook sets `suspended_at` too.
    if installation.deleted_at:
        return GITHUB_APP_NOT_INSTALLED
    if installation.is_active:
        return None
    return GITHUB_APP_SUSPENDED if installation.suspended_at else GITHUB_APP_NOT_INSTALLED


def mapping_installations(mappings) -> dict:
    """`{mapping.id: (installation row or None, error code or None)}`.

    The mapping's repository names its installation; when that row has moved to
    another workspace, it is gone for this one. A legacy mapping has no
    repository, only GitHub's installation id: that is looked up among its
    workspace's rows, all legacy mappings in one query. Without any row the
    mapping counts as connected and GitHub decides.

    Several mappings: pass them with `select_related("repository__installation")`.
    """
    legacy = [mapping for mapping in mappings if not mapping.repository_id]
    legacy_rows = {}
    if legacy:
        rows = GithubAppInstallation.all_objects.filter(
            workspace_id__in={mapping.workspace_id for mapping in legacy},
            installation_id__in={mapping.github_installation_id for mapping in legacy},
        ).order_by(F("deleted_at").desc(nulls_first=True))
        # The live row comes first, then the one deleted last.
        for row in rows:
            legacy_rows.setdefault((row.workspace_id, row.installation_id), row)

    result = {}
    for mapping in mappings:
        if mapping.repository_id:
            installation = mapping.repository.installation
            if installation.workspace_id != mapping.workspace_id:
                result[mapping.id] = (None, GITHUB_APP_NOT_INSTALLED)
                continue
        else:
            installation = legacy_rows.get((mapping.workspace_id, mapping.github_installation_id))
        result[mapping.id] = (installation, installation_error(installation) if installation else None)
    return result


def replaced_installation_error(mapping):
    """For a mapping whose installation is gone while its workspace has
    another, active one: `(error code, account of the active one)`, else None.
    """
    active = GithubAppInstallation.objects.filter(workspace_id=mapping.workspace_id, is_active=True).first()
    if not active:
        return None
    # `rebind_repositories` moves the mapping as soon as `active` can see its
    # repository, unless it is a legacy mapping, its repository row is not
    # left to this workspace, or the project attached the repository again.
    attached_again = RepoProjectMapping.objects.filter(project_id=mapping.project_id, repository__installation=active)
    movable = (
        rebindable_repositories(active)
        .filter(pk=mapping.repository_id)
        .exclude(github_repository_id__in=attached_again.values("repository__github_repository_id"))
    )
    code = GITHUB_APP_NO_REPOSITORY_ACCESS if movable.exists() else GITHUB_REPOSITORY_OUTDATED
    return code, active.account_login


def mark_uninstalled(installation) -> bool:
    """The app is gone on GitHub: soft-delete the installation row, if it is
    still live, and nothing else. Returns whether it was.

    Soft-delete (not just is_active=False) so the unique installation_id claim
    is freed (see N6/I3). The enabled repos and the mappings on them stay live
    (D3), for `rebind_repositories` to pick up after a reinstall.
    """
    now = timezone.now()
    updated = GithubAppInstallation.objects.filter(pk=installation.pk).update(
        is_active=False, suspended_at=installation.suspended_at or now, deleted_at=now, updated_at=now
    )
    return bool(updated)


def rebindable_repositories(installation):
    """The live enabled repos that a former, now deleted installation of
    `installation`'s workspace left behind."""
    mapped_elsewhere = RepoProjectMapping.objects.filter(repository=OuterRef("pk")).exclude(
        workspace_id=installation.workspace_id
    )
    return GithubEnabledRepository.objects.filter(
        # An installation row can change workspace (reconnect elsewhere), its
        # mappings do not: they must not reach the new installation.
        ~Exists(mapped_elsewhere),
        installation__workspace_id=installation.workspace_id,
        installation__deleted_at__isnull=False,
    )


def rebind_repositories(installation, live_repositories) -> None:
    """Take over what a former installation of the same workspace left behind.

    A reinstall gets a new installation id from GitHub, so a new row, while the
    enabled repos and their project mappings still hang on the dead one.
    `live_repositories` is GitHub's list for `installation`: only what the new
    installation can see is taken over, matched by GitHub repository id.

    Legacy mappings are not rebound: without a repository row they carry no
    GitHub repository id, and a name is not proof enough.
    """
    github_repos = {repo.get("id"): repo for repo in live_repositories}
    old_rows = (
        rebindable_repositories(installation).filter(github_repository_id__in=github_repos).order_by("-created_at")
    )
    # Nothing to do nearly always, so no lock for it. Only a project mapped to
    # both the old and the new row (below) leaves something to look at again.
    if not old_rows.exists():
        return

    with transaction.atomic():
        installation = (
            GithubAppInstallation.objects.select_for_update()
            .filter(pk=installation.pk, workspace_id=installation.workspace_id, is_active=True)
            .first()
        )
        if not installation:
            return
        old_rows = list(old_rows)
        # Attach, set-default and remove serialise on the project.
        projects = RepoProjectMapping.objects.filter(repository__in=old_rows).values("project_id")
        list(Project.objects.select_for_update(no_key=True).filter(pk__in=projects).order_by("pk"))

        now = timezone.now()
        current = {
            repo.github_repository_id: repo
            for repo in GithubEnabledRepository.objects.filter(
                installation=installation, github_repository_id__in=github_repos
            )
        }
        for old in old_rows:
            mappings = RepoProjectMapping.objects.filter(repository=old)
            target = current.get(old.github_repository_id)
            if target:
                # Enabled again since the reinstall (or a second old row): only
                # the mappings move. A project that attached the repository
                # again too would end up with it twice, so it keeps both.
                attached = RepoProjectMapping.objects.filter(repository=target).values("project_id")
                mappings.exclude(project_id__in=attached).update(
                    repository=target, github_installation_id=installation.installation_id, updated_at=now
                )
                if not mappings.exists():
                    GithubEnabledRepository.objects.filter(pk=old.pk).update(deleted_at=now, updated_at=now)
            else:
                github_repo = github_repos[old.github_repository_id]
                GithubEnabledRepository.objects.filter(pk=old.pk).update(
                    installation=installation,
                    full_name=github_repo["full_name"],
                    private=github_repo.get("private", False),
                    default_branch=github_repo.get("default_branch") or "",
                    html_url=github_repo.get("html_url") or "",
                    updated_at=now,
                )
                mappings.update(github_installation_id=installation.installation_id, updated_at=now)
                current[old.github_repository_id] = old


def soft_delete_installations(installations, *, include_git_links: bool = False) -> dict:
    """Soft-delete `installations` plus their enabled repos and project
    mappings (and, if `include_git_links`, their issue git links). The team
    repositories pointing at those mappings are hard-deleted.

    `installations` may be a `GithubAppInstallation` queryset or any plain
    iterable of instances (e.g. `[installation]`).

    Returns counts: `{"installations": n, "repositories": n, "mappings": n,
    "git_links": n}`.
    """
    now = timezone.now()

    with transaction.atomic():
        if hasattr(installations, "values_list"):
            inst_ids = list(installations.values_list("id", flat=True))
        else:
            inst_ids = [installation.id for installation in installations]
        if not inst_ids:
            return {"installations": 0, "repositories": 0, "mappings": 0, "git_links": 0}

        # `rebind_repositories` holds this lock while it moves repositories and
        # mappings to an installation: read them only when it is through.
        rows = list(GithubAppInstallation.all_objects.select_for_update().filter(id__in=inst_ids).order_by("pk"))
        ws_ids = [row.workspace_id for row in rows]
        external_installation_ids = [row.installation_id for row in rows]
        repo_qs = GithubEnabledRepository.objects.filter(installation_id__in=inst_ids)
        repo_ids, repo_names = zip(*repo_qs.values_list("id", "full_name")) if repo_qs.exists() else ((), ())

        # F4: legacy mappings (created before the repository FK existed)
        # store only `github_installation_id` -- the real GitHub installation
        # id -- with `repository` left null, so they are invisible to the
        # `repository__installation_id__in` filter alone and would survive a
        # force-disconnect / app-id reset.
        mapping_ids = list(
            RepoProjectMapping.all_objects.filter(
                Q(repository__installation_id__in=inst_ids)
                | Q(repository__isnull=True, github_installation_id__in=external_installation_ids),
                deleted_at__isnull=True,
            ).values_list("id", flat=True)
        )
        # Mappings first: the update locks them, so a concurrent team
        # repository write (which locks its mapping) either lands before and
        # is deleted here, or finds the mapping gone.
        mapping_count = RepoProjectMapping.all_objects.filter(id__in=mapping_ids, deleted_at__isnull=True).update(
            deleted_at=now, updated_at=now
        )
        ProjectTeamRepository.all_objects.filter(mapping_id__in=mapping_ids).delete()

        git_link_count = 0
        if include_git_links:
            git_link_count = IssueGitLink.all_objects.filter(
                deleted_at__isnull=True, workspace_id__in=ws_ids, github_repo__in=repo_names
            ).update(deleted_at=now, updated_at=now)

        GithubEnabledRepository.all_objects.filter(id__in=repo_ids).update(deleted_at=now, updated_at=now)
        GithubAppInstallation.all_objects.filter(id__in=inst_ids).update(
            is_active=False, deleted_at=now, updated_at=now
        )

        return {
            "installations": len(inst_ids),
            "repositories": len(repo_ids),
            "mappings": mapping_count,
            "git_links": git_link_count,
        }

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
from django.db.models import F, Q
from django.utils import timezone

from plane.db.models.integration.github_app import GithubAppInstallation, GithubEnabledRepository
from plane.db.models.integration.github_sync import IssueGitLink, ProjectTeamRepository, RepoProjectMapping
from plane.services.github.client import GITHUB_APP_NOT_INSTALLED, GITHUB_APP_SUSPENDED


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

    The mapping's repository names its installation. A legacy mapping has no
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
        else:
            installation = legacy_rows.get((mapping.workspace_id, mapping.github_installation_id))
        result[mapping.id] = (installation, installation_error(installation) if installation else None)
    return result


def mark_uninstalled(installation) -> None:
    """The app is gone on GitHub: soft-delete the installation row, if it is
    still live, and nothing else.

    Soft-delete (not just is_active=False) so the unique installation_id claim
    is freed (see N6/I3). The enabled repos and the mappings on them stay live
    (D3), for `rebind_repositories` to pick up after a reinstall.
    """
    now = timezone.now()
    GithubAppInstallation.objects.filter(pk=installation.pk).update(
        is_active=False, suspended_at=installation.suspended_at or now, deleted_at=now, updated_at=now
    )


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

        target_installations = GithubAppInstallation.objects.filter(id__in=inst_ids)
        ws_ids = list(target_installations.values_list("workspace_id", flat=True))
        external_installation_ids = list(target_installations.values_list("installation_id", flat=True))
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

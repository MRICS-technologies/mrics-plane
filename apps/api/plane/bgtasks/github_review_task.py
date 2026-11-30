# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Copy a GitHub "changes requested" review into Plane comments (D10).

Queued by the pull_request_review webhook after its transaction commits, so
the GitHub call never runs inside the webhook (GitHub's 10s delivery timeout)
or inside a DB transaction.
"""

import logging
from html import escape

from celery import shared_task
from django.db import transaction

from plane.services.github.client import MAX_REVIEW_COMMENTS, GitHubClient
from plane.services.github.state_automation import (
    branch_link_for,
    create_github_comment,
    https_link,
    lock_live_item,
    resolve_actor,
)

logger = logging.getLogger(__name__)


def _paragraphs(text):
    return "".join(f"<p>{escape(line)}</p>" for line in str(text or "").splitlines() if line.strip())


def review_comment_html(reviewer_login, pr_number, review_url, body, inline_comments):
    """Plane comment HTML built only by us: every GitHub string is escaped,
    and only an https review URL is linked. `inline_comments` is None when
    GitHub could not be asked for them."""
    parts = [
        f"<p>Changes requested by <strong>{escape(str(reviewer_login))}</strong> on "
        f"{https_link(review_url, f'PR #{int(pr_number)}')}</p>",
        _paragraphs(body),
    ]
    if inline_comments:
        items = []
        for comment in inline_comments:
            line = comment.get("line") or comment.get("original_line")
            where = f"{comment.get('path') or ''}:{line}" if line else str(comment.get("path") or "")
            text = "<br>".join(escape(row) for row in str(comment.get("body") or "").splitlines())
            items.append(f"<li><p><code>{escape(where)}</code> {text}</p></li>")
        parts.append(f"<ul>{''.join(items)}</ul>")
        if len(inline_comments) >= MAX_REVIEW_COMMENTS:
            # Only the first page is fetched; GitHub does not say how many more.
            parts.append("<p>…and more comments on GitHub.</p>")
    elif inline_comments is None:
        parts.append("<p>Inline comments could not be loaded from GitHub; open the review to read them.</p>")
    return "".join(parts)


@shared_task
def copy_github_review_to_issues(
    installation_id,
    repo,
    pr_number,
    review_id,
    review_url,
    review_body,
    reviewer_login,
    reviewer_github_id,
    pr_author_github_id,
    head_ref,
    issue_ids,
):
    owner, _, name = repo.partition("/")
    try:
        inline_comments = GitHubClient.for_installation(installation_id).list_review_comments(
            owner, name, pr_number, review_id
        )
    except Exception:
        # Any failure (network, auth, app not configured, bad JSON): copy the
        # summary and the link anyway, once -- no retry loop (case 26a).
        logger.warning("GitHub review %s: inline comments unavailable for %s#%s", review_id, repo, pr_number)
        inline_comments = None

    comment_html = review_comment_html(reviewer_login, pr_number, review_url, review_body, inline_comments)
    for issue_id in sorted(issue_ids):
        with transaction.atomic():
            issue = lock_live_item(issue_id)
            if issue is None:
                continue
            actor_id = resolve_actor(
                issue, [reviewer_github_id, pr_author_github_id], branch_link_for(issue.id, repo, head_ref)
            )
            create_github_comment(issue, actor_id, f"review:{review_id}", comment_html)

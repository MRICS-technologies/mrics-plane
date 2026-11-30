# ADR: GitHub PR → work-item state automation

## Status

Accepted

## Date

2026-11-30

## Context

Linked GitHub branches and PRs already create and update PR links on Plane work items
([pull-request-linking.md](pull-request-linking.md)), but nothing moves the item's state. The product owner
wants items to move on branch link, PR ready, review, close and merge, opt-in per project, without ever undoing a
human's decision (product plan: `github-pr-state-sync-plan.md`, decisions D1–D10).

Facts that shaped the design:

- One repository can be mapped to several projects, and one PR can fan out to items in several projects.
- The webhook records the delivery row and all its processing in one transaction: a duplicate delivery id fails on
  the unique constraint and is acknowledged with no side effects; any other error rolls everything back so GitHub's
  retry still works.
- GitHub gives a webhook about 10 seconds to answer.
- Plane state changes go through `lock_issue_for_transition` + `sync_auto_state_worklog` in the request
  transaction, then the async `issue_activity` task writes the activity.

## Decision

1. **A project-level settings row**, `GithubStateAutomation(project)`: one live row per project, five nullable
   target-state FKs, `merge_rule`, `target_branch`. Each item uses its own project's row.
2. **A pure rule function**, `decide_transition(current, event, settings, context)` in
   `plane/services/github/state_automation.py`, over small dataclasses. The DB side in the same module loads them,
   locks the item, re-reads its state, and applies the decision.
3. **State changes happen in the webhook transaction**, synchronously, items locked in issue-id order, Plane's
   activity task queued on commit.
4. **The review copy is async**: a Celery task queued on commit fetches the inline comments from GitHub and writes
   the comments, one item per transaction.
5. **Per-link flags** on `IssueGitLink`: `last_review_submitted_at` (latest review wins per item) and
   `moved_back_by_close` (a reopen may only undo what the close rule did).

## Alternatives considered

### Fields on `RepoProjectMapping`

One repository can be mapped to several projects and a project can have several repositories. Rules on the mapping
would differ per repository inside one project and need copying to every mapping; the states belong to the project.
Rejected.

### State changes in an async task

Would give the webhook less to do, but a second place to dedupe: a retried task, or a task running after a later
delivery, could re-apply a stale event. Doing it in the delivery's transaction keeps one dedupe (the delivery row),
one ordering check (the PR link's `github_updated_at`) and all-or-nothing rollback. The work is a handful of row
updates per item.

### Review fetch inside the webhook

A GitHub API call inside the webhook would risk GitHub's 10-second timeout and hold a DB transaction open over the
network. The comment is not needed for the state change, so it is fetched after commit; a failed fetch still copies
the summary and link, without a retry loop.

### Deriving "latest review" and "moved back" from history

Comparing against the item's activity history or other links would need extra queries and guesses. Two small fields
on the link that the event already locks are exact and cheap.

### Do nothing / leave it manual

Humans keep moving items by hand, which is what the request exists to remove. The automation is off by default, so
"do nothing" stays the behaviour for any project that does not enable it.

## Consequences

- One additive migration (`0135`); no new service, queue or setting outside the DB.
- Upstream Plane edit: `track_state` writes the state activity comment as `updated the state via GitHub PR #N to`
  when `requested_data` carries `github_pr`. The web does not display that comment yet.
- The GitHub Apps must subscribe to `pull_request_review` (owner action); without it review rules silently never
  fire.
- Automation errors roll the delivery back with the link updates; GitHub shows a failed delivery and can redeliver.

## When to revisit

- Commit-message `Closes` keywords, or `Closes` creating links, are needed.
- Webhook latency grows with very large fan-outs (many items per PR).

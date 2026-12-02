# GitHub state automation

When a linked branch, pull request or review moves on GitHub, Plane moves the linked work items to the state the project picked for that step. It is **off until a project admin turns it on**, it only moves items forward (plus two explicit "back to work" rules), and it never touches an item a human put in Done or Cancelled.

Design record: [adr-state-automation.md](./adr-state-automation.md). API contract: [state-automation.openapi.yaml](./state-automation.openapi.yaml).

## What happens

| GitHub event                                         | Work item moves to                         | Only if                                                                        |
| ---------------------------------------------------- | ------------------------------------------ | ------------------------------------------------------------------------------ |
| Branch created or linked from Plane                  | **Branch linked** state                    | the item is in a backlog or unstarted state                                    |
| PR opened as a draft                                 | nothing (the PR link is still recorded)    |                                                                                |
| PR opened (not draft) / marked ready for review      | **Ready for review** state                 | that is forward from where the item is                                         |
| PR converted back to draft                           | **Branch linked** state                    | the item is exactly in the ready-for-review state                              |
| PR closed without merging                            | **Branch linked** state                    | the item is exactly in the ready-for-review state; Plane remembers it did this |
| PR reopened (not draft)                              | **Ready for review** state                 | the close rule above moved it back and it is still in the branch-linked state  |
| Review: changes requested                            | **Changes requested** state (default Todo) | the item is in any started state; the review is also copied into Plane (below) |
| Review: approved                                     | **Approved** state                         | that is forward from where the item is                                         |
| Review: commented, dismissed, edited                 | nothing                                    |                                                                                |
| PR merged into the target branch                     | **Merged** state (default Done)            | merge rule and multi-PR rule below; a merge comment is always added            |
| PR merged into another branch                        | nothing, merge comment only                |                                                                                |
| `synchronize`, `edited`, `labeled`, any other action | nothing                                    |                                                                                |

"Forward" is Plane's group order, triage < backlog < unstarted < started < completed, then the state's position (`sequence`) inside its group. Items in a **completed** or **cancelled** state are never moved by automation, and neither are triage (intake not accepted yet) or draft items. If a human moves an item out of Done again, it is a normal item again.

Every item linked to the PR is checked on its own: a shared branch moves each item from its own current state, using its **own project's** settings (one repository can be mapped to several projects with different rules).

### Merges

- **Target branch**: the setting, or when blank, the repository's default branch from the webhook. Merging into anything else (feature → staging) only comments.
- **Merge rule** (`merge_rule`):
  - `all_linked` (default): every item linked through the branch moves. An item matched only by the issue key in the PR title or branch name moves only if the PR title or body says `Closes/Fixes/Resolves <ID>` for it (`Closes TP-12`, `fixes: tp-12`, case-insensitive). Once the PR's branch is linked to that item, its next PR event makes it a branch match.
  - `closes_only`: only items named that way move.
- **Several PRs (D8)**: an item with another linked PR (in any repository) that is still open waits. Each merge comment says `(k of m)`: k merged PRs out of m merged or open PRs for that item (closed-unmerged PRs do not count). The last merge moves the item.
- A revert PR merging adds its own merge comment and never reopens anything.
- A merge closes the item's running automatic time-tracking session at `merged_at`, not at delivery time. A session that started at or after `merged_at` (the delivery arrived late) is closed at delivery time instead.

### Reviews

- A review counts for an item when any of these hold:
  - GitHub reports the reviewer as the repository's owner, an organization member or a collaborator (`author_association` `OWNER`, `MEMBER` or `COLLABORATOR`);
  - the repository is private (only people with access can review it);
  - the reviewer's GitHub account is linked in Plane to an active user who is an active member of the item's workspace. GitHub reports an organization member whose membership is private as `NONE` or `CONTRIBUTOR`, which is why this rule exists.

  Any other review (a drive-by reviewer on a public repository) does nothing for that item: it is not recorded as the latest review, moves nothing and is not copied into Plane.

- Only the newest approve / changes-requested review per item decides. A review submitted earlier than the last one Plane applied for that item (for example one reviewer's changes request delivered after another's approval) does not move it.
- **Changes requested** copies the review into a Plane comment on **every** linked item of a project with automation on, including items that do not move (already Todo or earlier, Done, Cancelled). The copy runs in the background after the webhook answers.

## Settings

Project settings → GitHub → "Automate states" (UI by the front end; API below). One row per project.

| Field                        | Meaning                                                 | Default when first saved       |
| ---------------------------- | ------------------------------------------------------- | ------------------------------ |
| `enabled`                    | automation on/off                                       | `false`                        |
| `branch_linked_state_id`     | target for branch linked / back to work                 | first `started` state          |
| `ready_for_review_state_id`  | target for PR ready                                     | `null`                         |
| `changes_requested_state_id` | target for changes requested                            | first `unstarted` state (Todo) |
| `approved_state_id`          | target for approved                                     | `null`                         |
| `merged_state_id`            | target for merged                                       | first `completed` state (Done) |
| `merge_rule`                 | `all_linked` or `closes_only`                           | `all_linked`                   |
| `target_branch`              | branch whose merges count as done; blank = repo default | `""`                           |

A `null` target means "do nothing" for that step. A target state is stored by id, so renaming it is fine. If it is deleted, the next event that needs it clears the setting, skips the move and adds one activity entry to that item: "GitHub automation skipped: the target state was deleted".

```text
GET   /api/workspaces/<slug>/projects/<project-id>/github/state-automation/   project admins and members
PATCH /api/workspaces/<slug>/projects/<project-id>/github/state-automation/   project admins; partial body
```

Before the first `PATCH`, `GET` returns `enabled: false`, the defaults above and `id: null`. The first `PATCH` creates the row from those defaults and applies the body. Errors are `400` with field errors: unknown keys, a state that is not a live non-triage state of this project, a bad `merge_rule`, a `target_branch` longer than 255 characters or containing whitespace or `..`. Guests and non-members get `403`; a request without a session gets `401`.

## Product decisions (D1–D10)

| #   | Decision                                                                                                                      |
| --- | ----------------------------------------------------------------------------------------------------------------------------- |
| D1  | Opt-in per project, off by default.                                                                                           |
| D2  | Each trigger maps to a state the project picks, or "do nothing".                                                              |
| D3  | Defaults when first saved: branch linked → first started; review → none; changes → first unstarted; merged → first completed. |
| D4  | Merge moves every branch-linked item; title-only matches need a Closes keyword. Setting: `all_linked` / `closes_only`.        |
| D5  | Done only for merges into the target branch (default: the repository's default branch).                                       |
| D6  | Forward only, except the two back-to-work rules; never touch completed/cancelled items.                                       |
| D7  | Actor: the PR author's Plane user, else the branch link's creator, else the item's creator, else the workspace owner.         |
| D8  | An item with several open PRs reaches Done only when its last one merges; earlier merges say "k of m".                        |
| D9  | One merge comment per item per PR.                                                                                            |
| D10 | Changes requested → Todo, and the review is copied into Plane.                                                                |

## What it writes

- **State change**: the item's state, its automatic time-tracking session (opened when it enters a started state, closed when it leaves), and Plane's normal state activity and notification, by the D7 actor. The activity's `comment` is `updated the state via GitHub PR #17 to` (followed by the new state, as for every state activity) for PR and review events (`requested_data` carries `github_pr: {repo, number}`); a branch linked from Plane is attributed to the user who did it, with no suffix.
- **Actor (D7)**: a GitHub user counts when an `Account(provider="github")` links their numeric GitHub id to an active Plane user who is an active member of the item's workspace.
- **Merge comment** (`external_source="github"`, `external_id="pr-merged:<owner/repo>#<n>"`, once per item): `<a href="…/pull/17">PR #17</a> merged into <code>main</code> by octocat (1 of 2)`. Written only when the item's project has automation on.
- **Review copy** (`external_id="review:<review-id>"`, once per item): "Changes requested by **reviewer** on PR #N" linked to the review, the review summary, then each inline comment as `path:line` + text. Inline comments come from `GET /repos/{owner}/{repo}/pulls/{n}/reviews/{id}/comments` (first 100; when there are 100, the comment ends with "…and more comments on GitHub."). If that call fails, the comment still has the summary and link and says the inline comments could not be loaded; there is no retry. Its author is the reviewer's Plane user if linked, else the D7 chain.
- Every string from GitHub is HTML-escaped before it is put in a comment, and only `https://` links are kept.

## Known limits

- `Closes …` is read from the PR title and body only, never from commit messages.
- A `Closes …` line naming an item that is not otherwise linked to the PR (no branch link, not the single key match) does nothing; it does not create a link.
- A second PR from the **same head branch** for the same item and repository does not get its own link (existing unique constraint on branch/PR refs), so it is not automated for that item.
- Deleting a branch on GitHub does nothing (Plane does not subscribe to `delete`).
- Parent/epic items move only when they are linked themselves; nothing cascades to children or parents.
- Archived, deleted, draft and triage items, and items of an archived project, are skipped (no move, no comment); their PR links still update.
- In the web app, the state activity row shows its own text ("set the state to X"), not the server `comment`, so "via GitHub PR #N" is not visible until the front end renders it; the "skipped" note (`field="github"`) has no renderer yet either.

## Deploy notes

- One additive migration, `db.0135_github_state_automation` (new table `github_state_automations`, two columns on `issue_git_links`). No environment variables.
- **Owner action**: in each existing GitHub App (Scalezy and MRICS) → **Permissions & events** → subscribe to **Pull request review**, then each installation accepts the new event. The existing `pull_requests: read` permission already covers it. Until then the review rules never fire; nothing errors. Apps created from the manifest from now on include it.
- Automation stays off until a project admin enables it for the project.
- Rollback: switch it off per project (immediate). Code rollback is the previous image; the migration is additive and can stay.
- Staging has GitHub sync neutralised: test with the separate staging GitHub App on a test repository (case 33).

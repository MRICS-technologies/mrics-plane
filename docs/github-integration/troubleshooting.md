# Troubleshooting — GitHub integration

## Organization access

**Symptom:** the GitHub install dialog only shows your personal account — your
organizations are missing.

**Why:** organizations can restrict third-party application access. A GitHub
App created under a _personal_ account is not automatically allowed for an
organization with restrictions. Apps created under the organization itself are
always allowed for that organization.

**Fix (pick one):**

1. **Create the app under the organization** (recommended):
   - Instance admin → GitHub App → fill the **Organization** field before
     clicking _Create GitHub App_ → the app becomes organization-owned
   - Reconnect each workspace (recreating the app resets connections
     automatically)
2. **Approve the app in the organization:**
   - GitHub → Organization → **Settings → Third-party access** →
     allow this GitHub App (or relax the org policy)

The same org that owns the app can always install it. Other orgs may still need
approval under their own third-party access policy.

## Webhook deliveries

**Symptom:** PR events don't appear on issues, or link states are stale.

Check GitHub's side first: GitHub App settings → **Advanced → Recent
deliveries**:

- **No deliveries** → the app is not subscribed to `pull_request` / `push`, or
  the webhook URL is wrong (it must point to `/api/github/webhook/`)
- **Red / failed deliveries** → GitHub could not reach the endpoint; check
  network/firewall (the URL must be publicly reachable)
- **Green 2xx deliveries but no links** → the event arrived but did not
  correlate: the PR's head branch must match a linked branch name, or the PR
  title must contain the issue ID

## Reconnecting after the app was recreated

Recreating the GitHub App (new app id) **automatically resets** every
workspace: installations, enabled repositories, project mappings, and issue
links are cleaned up. Each workspace then simply **connects again**
(Workspace Settings → GitHub → Connect).

If you see a _"Remove project mappings before disconnecting"_ message on a
healthy installation, that is the safety guard: the confirm dialog explains it
removes the mappings too — confirm once and the disconnect proceeds.

## After uninstalling or reinstalling the app on GitHub

**Uninstall:** nothing is deleted in the projects. Attached repositories stay in
**Project Settings → GitHub** with a **Disconnected** badge, and existing branch
and PR links stay on the issues. Creating a branch says that the app is no
longer installed. Plane learns about the uninstall from GitHub's webhook or, if
it missed that, the next time someone creates a branch or opens the repository
picker. In that second case GitHub answers 404, and Plane first checks that
GitHub knows the app at all: a wrong API base URL or app id is reported as
rejected credentials and disconnects nothing. The API log has one warning,
`marked as uninstalled`, for every uninstall found this way.

**Reinstall:** Workspace Settings → GitHub → **Connect GitHub**. The enabled
repositories and their project mappings move to the new installation, project
and team defaults included, if the new installation can access the repository.
A repository that is still **Disconnected** afterwards:

- is not in the app's **Repository access** on GitHub: add it there, then open
  Workspace Settings → GitHub again. If the repository belongs to another
  account, remove it in Project Settings → GitHub. Creating a branch says that
  the app has no access to the repository
- or was attached again in the same project in the meantime: remove the
  Disconnected row
- or was attached by an old Plane version that did not store GitHub's
  repository id: enable the repository in Workspace Settings → GitHub first,
  then remove the Disconnected row, attach the repository again and set its
  defaults again

In the last two cases creating a branch says that the repository is attached
through an earlier installation.

A **suspended** app shows the same badge. Unsuspend it on GitHub; there is
nothing to reconnect.

**Disconnect** in Plane is different: it removes the project mappings, so
connecting again does not bring them back.

## "Something went wrong" in the repository picker

If the app is uninstalled or suspended, or GitHub rejects the app's credentials,
the text below the title says so. Otherwise GitHub is unreachable or
rate-limited, or the app is not configured: retry, then check the API logs.

## Branch creation errors

| Message                                                                                          | Meaning                                                                                                                                                                                                                           |
| ------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `No GitHub repository mapping configured for this project`                                       | Attach a repo in Project Settings first                                                                                                                                                                                           |
| `Branch already exists`                                                                          | The issue is already linked to that branch — reuse the link                                                                                                                                                                       |
| `GitHub App is not configured`                                                                   | The instance admin hasn't created the app yet                                                                                                                                                                                     |
| `The GitHub app is no longer installed on <account>`                                             | The app was uninstalled on GitHub: a workspace admin reconnects it, see above                                                                                                                                                     |
| `The GitHub app is connected to <account> but has no access to <repo>`                           | The app was installed again without this repository: give it access on GitHub, then open the repository list in Workspace Settings → GitHub. If the repository belongs to another account, remove it in Project Settings → GitHub |
| `<repo> is attached through an earlier installation of the GitHub app`                           | Remove the repository in Project Settings → GitHub, then attach it again if it is missing, see above                                                                                                                              |
| `The GitHub app is suspended on <account>`                                                       | Unsuspend it in that account's GitHub settings → **Installed GitHub Apps**                                                                                                                                                        |
| `GitHub rejected this server's GitHub App credentials`                                           | The app id, private key or API base URL is wrong, or the key was revoked: the instance admin checks the GitHub App settings                                                                                                       |
| `Base branch '<branch>' not found in <repo>, or the GitHub app has no access to this repository` | Check the base branch in Project Settings → GitHub, then the app's **Repository access** on GitHub                                                                                                                                |
| `GitHub could not complete this request`                                                         | GitHub is unreachable, rate-limited or refused this one request: try again, then check the API logs                                                                                                                               |
| `Link expired` page after connecting                                                             | The install state token was already used or too old — click **Connect** again                                                                                                                                                     |

## Still stuck?

Check the API container logs for `POST /api/github/webhook/` entries and
GitHub App → Advanced → Recent deliveries, then report both.

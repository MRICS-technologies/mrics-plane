/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useParams } from "next/navigation";
import useSWR from "swr";
// plane imports
import { GITHUB_ISSUE_GIT_LINKS_KEY } from "@plane/constants";
import type { IIssueActivity, TIssueGitLink } from "@plane/types";

/** GitHub state automation writes the state activity's `comment` as "updated the state via GitHub PR #17 to". */
const VIA_GITHUB_PR = /via GitHub PR #(\d+)/;

type Props = {
  activity: Pick<IIssueActivity, "comment" | "issue" | "project" | "workspace_detail">;
};

/** " via GitHub PR #N" after a state change made by GitHub state automation; nothing otherwise. Links to the PR
 * when the work item's GitHub links are already loaded (by its GitHub panel) and exactly one of them is PR #N. */
export function ActivityViaGithubPr(props: Props) {
  const { activity } = props;
  const { workspaceSlug: routeWorkspaceSlug } = useParams();
  const prNumber = Number(activity.comment?.match(VIA_GITHUB_PR)?.[1]) || undefined;
  const workspaceSlug = activity.workspace_detail?.slug ?? routeWorkspaceSlug?.toString();
  // No fetcher: this only reads what the GitHub panel has cached, and never requests the links itself.
  const { data: gitLinks } = useSWR<TIssueGitLink[]>(
    prNumber && workspaceSlug && activity.issue
      ? GITHUB_ISSUE_GIT_LINKS_KEY(workspaceSlug, activity.project, activity.issue)
      : null,
    null
  );

  if (!prNumber) return null;

  // The same number in two repositories is ambiguous: no link then.
  const urls = new Set(
    (gitLinks ?? []).filter((link) => link.kind === "pr" && link.pr_number === prNumber).map((link) => link.url)
  );
  const href = urls.size === 1 ? [...urls][0] : undefined;
  const label = `GitHub PR #${prNumber}`;

  return (
    <>
      {" via "}
      {href?.startsWith("https://") ? (
        <a href={href} target="_blank" rel="noopener noreferrer" className="font-medium text-primary hover:underline">
          {label}
        </a>
      ) : (
        label
      )}
    </>
  );
}

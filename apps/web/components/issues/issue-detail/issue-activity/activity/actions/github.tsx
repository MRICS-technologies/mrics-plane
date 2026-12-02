/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { observer } from "mobx-react";
import { Github } from "@makeplane/propel/icons";
// hooks
import { useIssueDetail } from "@/hooks/store/use-issue-detail";
// components
import { IssueActivityBlockComponent } from "./";

type TIssueGithubActivity = { activityId: string; ends: "top" | "bottom" | undefined };

/** A note from GitHub state automation, e.g. a move it skipped because the target state was deleted. */
export const IssueGithubActivity = observer(function IssueGithubActivity(props: TIssueGithubActivity) {
  const { activityId, ends } = props;
  // hooks
  const {
    activity: { getActivityById },
  } = useIssueDetail();

  const activity = getActivityById(activityId);

  if (!activity) return <></>;

  return (
    <IssueActivityBlockComponent
      icon={<Github className="h-3.5 w-3.5 flex-shrink-0 text-secondary" aria-hidden="true" />}
      activityId={activityId}
      ends={ends}
      // The server attributes the note to whoever triggered the event, but the automation skipped the move, not them.
      hideActor
    >
      {/* The server's own English sentence, e.g. `GitHub automation skipped: the target state was deleted`. */}
      {activity.comment}
    </IssueActivityBlockComponent>
  );
});

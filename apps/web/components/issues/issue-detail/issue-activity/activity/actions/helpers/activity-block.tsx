/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import type { ReactNode } from "react";
import { HierarchyOutline } from "@makeplane/propel/icons";
// plane imports
import { ActivityTimelineItem, ActivityTimelineTimestamp } from "@plane/blocks/activity";
import { renderFormattedTime, renderFormattedDate, calculateTimeAgo } from "@plane/utils";
import { useIssueDetail } from "@/hooks/store/use-issue-detail";
import { usePlatformOS } from "@/hooks/use-platform-os";
// local imports
import { IssueUser } from "../";
import { IssueCreatorDisplay } from "./issue-creator";

type TIssueActivityBlockComponent = {
  icon?: ReactNode;
  activityId: string;
  ends: "top" | "bottom" | undefined;
  children: ReactNode;
  customUserName?: string;
  /** For entries whose text is a whole sentence of its own, not something the actor did. */
  hideActor?: boolean;
};

export function IssueActivityBlockComponent(props: TIssueActivityBlockComponent) {
  const { icon, activityId, ends, children, customUserName, hideActor = false } = props;
  // hooks
  const {
    activity: { getActivityById },
  } = useIssueDetail();

  const activity = getActivityById(activityId);
  const { isMobile } = usePlatformOS();
  if (!activity) return <></>;
  return (
    <ActivityTimelineItem
      icon={icon ?? <HierarchyOutline />}
      showConnector={ends !== "bottom"}
      actor={
        hideActor ? undefined : !activity?.field && activity?.verb === "created" ? (
          <IssueCreatorDisplay activityId={activityId} customUserName={customUserName} />
        ) : (
          <IssueUser activityId={activityId} customUserName={customUserName} />
        )
      }
      timestamp={
        <ActivityTimelineTimestamp
          tooltip={`${renderFormattedDate(activity.created_at)}, ${renderFormattedTime(activity.created_at)}`}
          disableTooltip={isMobile}
        >
          {calculateTimeAgo(activity.created_at)}
        </ActivityTimelineTimestamp>
      }
    >
      {children}
    </ActivityTimelineItem>
  );
}

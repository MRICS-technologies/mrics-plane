/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

export type TGithubInstallation = {
  id: string;
  installation_id: number;
  account_login: string;
  account_type: string;
  account_avatar_url: string;
  repository_selection: string;
  is_active: boolean;
  suspended_at: string | null;
  last_synced_at: string | null;
  created_at: string;
  updated_at: string;
};

export type TGithubEnabledRepository = {
  id: string;
  github_repository_id: number;
  full_name: string;
  is_enabled: boolean;
  private: boolean;
  default_branch: string;
  html_url: string;
  created_at: string;
  updated_at: string;
};

/** A repository visible to the installation on GitHub, merged with this
 * workspace's enabled-repository state. Returned by the live discovery
 * endpoint -- not persisted until enabled. */
export type TAvailableGithubRepository = {
  github_repository_id: number;
  full_name: string;
  private: boolean;
  default_branch: string;
  html_url: string;
  is_enabled: boolean;
};

export type TRepoProjectMappingRepositoryDetail = {
  id: string;
  github_repository_id: number;
  full_name: string;
  is_enabled: boolean;
  default_branch: string;
};

export type TRepoProjectMapping = {
  id: string;
  github_repo: string;
  base_branch: string | null;
  is_default: boolean;
  repo_label: string | null;
  repository_detail: TRepoProjectMappingRepositoryDetail | null;
  /** False when the GitHub App installation behind this mapping is gone or suspended. An older API leaves it out. */
  is_connected?: boolean;
  created_at: string;
  updated_at: string;
  /** Teams whose repository in this project is this mapping. List endpoint only. */
  default_for_teams?: { id: string; name: string }[];
  /** This mapping is the requesting user's team repository in this project. List endpoint only. */
  is_my_team_default?: boolean;
};

/** A workspace team and the mapping its branches go to in one project; null means the project default. */
export type TProjectTeamRepository = {
  team: { id: string; name: string; member_count: number };
  mapping_id: string | null;
};

export type TCreateMappingPayload = {
  repository_id: string;
  base_branch?: string;
  repo_label?: string;
};

export type TIssueGitLink = {
  id: string;
  kind: "branch" | "pr";
  ref: string;
  url: string;
  state: "open" | "merged" | "closed" | "unknown";
  detected_via: string;
  github_repo: string;
  /** Set on `kind: "pr"` links only. */
  pr_number?: number | null;
};

export type TCreateBranchResponse = {
  branch_name: string;
  url: string;
  /** Absent when the branch was already linked to the issue (idempotent replay). */
  sha?: string;
  /** True when an already-existing GitHub branch was linked instead of a new one being created. */
  linked_existing: boolean;
};

export type TWorkspaceGitHubInstallURLResponse = {
  install_url: string;
  expires_at: string;
};

/** Which items a merge moves: every branch-linked item, or only items named with Closes/Fixes/Resolves. */
export type TGithubStateAutomationMergeRule = "all_linked" | "closes_only";

/** A project's GitHub state automation. Before the first save, `id` and `updated_at` are null and the
 * values are the defaults the first save would store. A null state id means "do nothing". */
export type TGithubStateAutomation = {
  id: string | null;
  enabled: boolean;
  branch_linked_state_id: string | null;
  ready_for_review_state_id: string | null;
  changes_requested_state_id: string | null;
  approved_state_id: string | null;
  merged_state_id: string | null;
  merge_rule: TGithubStateAutomationMergeRule;
  /** Blank means each repository's default branch. */
  target_branch: string;
  updated_at: string | null;
};

/** PATCH body: only the keys that changed. */
export type TGithubStateAutomationUpdate = Partial<Omit<TGithubStateAutomation, "id" | "updated_at">>;

export type TApiError = {
  status?: number;
  data?: Record<string, unknown>;
};

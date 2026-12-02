/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useId, useRef, useState } from "react";
import type { KeyboardEvent, ReactNode } from "react";
import { observer } from "mobx-react";
import useSWR from "swr";
import { Button } from "@makeplane/propel/components/button";
import { InputField } from "@makeplane/propel/components/input-field";
import { RadioGroupField, RadioGroupFieldOption } from "@makeplane/propel/components/radio-group-field";
import { Switch } from "@makeplane/propel/components/switch";
import { LoadingOutline, WarningTriangleOutline } from "@makeplane/propel/icons";
// plane imports
import { Loader } from "@plane/blocks/skeleton";
import { setToast } from "@plane/blocks/toast";
import { GITHUB_PROJECT_STATE_AUTOMATION_KEY, STATE_GROUPS } from "@plane/constants";
import { useTranslation } from "@plane/i18n";
import type {
  TApiError,
  TGithubStateAutomation,
  TGithubStateAutomationMergeRule,
  TGithubStateAutomationUpdate,
} from "@plane/types";
// hooks
import { useProjectState } from "@/hooks/store/use-project-state";
// services
import { GithubSyncService } from "@/services/github-sync.service";
// local imports
import { DO_NOTHING_ID, StateAutomationTriggerRow } from "./state-automation-trigger-row";
import type { TStateAutomationOption } from "./state-automation-trigger-row";

const githubSyncService = new GithubSyncService();

type TField = keyof TGithubStateAutomationUpdate;

const TRIGGERS = [
  { key: "branch_linked", field: "branch_linked_state_id" },
  { key: "ready_for_review", field: "ready_for_review_state_id" },
  { key: "changes_requested", field: "changes_requested_state_id" },
  { key: "approved", field: "approved_state_id" },
  { key: "merged", field: "merged_state_id" },
] as const;

const I18N = "project_settings.github.state_automation";

/** The server's own target branch rules: no whitespace, no "..", at most 255 characters. */
const getBranchErrorKey = (branch: string): string | undefined => {
  if (/\s/.test(branch)) return `${I18N}.errors.branch_whitespace`;
  if (branch.includes("..")) return `${I18N}.errors.branch_dots`;
  if (branch.length > 255) return `${I18N}.errors.branch_too_long`;
  return undefined;
};

/** `{ field: "first message" }` for a 400, else undefined. */
const getFieldErrors = (error: unknown): Record<string, string> | undefined => {
  const apiError = error as TApiError | undefined;
  if (apiError?.status !== 400 || !apiError.data) return undefined;
  return Object.fromEntries(
    Object.entries(apiError.data).map(([field, messages]) => [
      field,
      String(Array.isArray(messages) ? messages[0] : messages),
    ])
  );
};

/** The server's text for a failure that isn't a 400 (`{ error }` from Plane, `{ detail }` from DRF), if any. */
const getServerMessage = (error: unknown): string | undefined => {
  const data = (error as TApiError | undefined)?.data;
  const message = data?.error ?? data?.detail;
  return typeof message === "string" && message ? message : undefined;
};

/** Gives the focus back to a control its save disabled, unless the user has moved on. */
const restoreFocus = (container: HTMLElement | null, selector: string) =>
  window.setTimeout(() => {
    if (document.activeElement === document.body) container?.querySelector<HTMLElement>(selector)?.focus();
  });

type Props = {
  workspaceSlug: string;
  projectId: string;
};

export const StateAutomation = observer(function StateAutomation(props: Props) {
  const { workspaceSlug, projectId } = props;
  const { t } = useTranslation();
  const { getProjectStates, fetchProjectStates } = useProjectState();
  const titleId = useId();
  const helperId = useId();
  const switchRef = useRef<HTMLDivElement>(null);
  const mergeRuleRef = useRef<HTMLDivElement>(null);
  // Keys with a save in flight: their controls show a pending state and take no new input.
  const [pendingFields, setPendingFields] = useState<ReadonlySet<TField>>(new Set());
  const pendingFieldsRef = useRef(new Set<TField>());
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<TField, string>>>({});
  // null while the field shows the saved value.
  const [branchDraft, setBranchDraft] = useState<string | null>(null);
  const [isRetrying, setIsRetrying] = useState(false);

  const {
    data: settings,
    error: loadError,
    isLoading,
    mutate,
  } = useSWR(GITHUB_PROJECT_STATE_AUTOMATION_KEY(workspaceSlug, projectId), () =>
    githubSyncService.getStateAutomation(workspaceSlug, projectId)
  );
  const projectStates = getProjectStates(projectId);
  // The project layout normally has them already; fetch only when it hasn't (same key as the States page).
  const { error: statesError, mutate: mutateStates } = useSWR(
    projectStates ? null : `PROJECT_STATES_${workspaceSlug}_${projectId}`,
    () => fetchProjectStates(workspaceSlug, projectId),
    { revalidateIfStale: false, revalidateOnFocus: false }
  );

  // Already in Plane's group order, then sequence. Triage states are left out: the server rejects them.
  const stateOptions: TStateAutomationOption[] = (projectStates ?? [])
    .filter((state) => state.group in STATE_GROUPS)
    .map((state) => ({ id: state.id, name: state.name, group: state.group, color: state.color, order: state.order }));
  const doNothingOption: TStateAutomationOption = { id: DO_NOTHING_ID, name: t(`${I18N}.do_nothing`) };

  const setPending = (fields: TField[], isPending: boolean) => {
    fields.forEach((field) =>
      isPending ? pendingFieldsRef.current.add(field) : pendingFieldsRef.current.delete(field)
    );
    setPendingFields(new Set(pendingFieldsRef.current));
  };

  /** PATCHes only `patch`'s keys: optimistic, then the server's row, or the old values back on failure.
   * Resolves to whether it saved. */
  const save = async (patch: TGithubStateAutomationUpdate, successToast: string): Promise<boolean> => {
    if (!settings) return false;
    const fields = Object.keys(patch) as TField[];
    if (fields.some((field) => pendingFieldsRef.current.has(field))) return false;
    const previous = Object.fromEntries(fields.map((field) => [field, settings[field]]));
    setPending(fields, true);
    setFieldErrors((errors) => ({ ...errors, ...Object.fromEntries(fields.map((field) => [field, undefined])) }));
    void mutate((current) => current && { ...current, ...patch }, { revalidate: false });
    try {
      const saved = await githubSyncService.updateStateAutomation(workspaceSlug, projectId, patch);
      // Take only this request's keys: overlapping saves can answer out of order, and a late row would
      // put back a value a newer save already changed.
      await mutate(
        (current) =>
          current &&
          ({
            ...current,
            ...Object.fromEntries(fields.map((field) => [field, saved[field]])),
            id: saved.id,
            updated_at: saved.updated_at,
          } as TGithubStateAutomation),
        { revalidate: false }
      );
      setToast({ type: "success", title: successToast });
      return true;
    } catch (error) {
      await mutate((current) => current && ({ ...current, ...previous } as TGithubStateAutomation), {
        revalidate: false,
      });
      const errors = getFieldErrors(error);
      const inline = Object.fromEntries(
        Object.entries(errors ?? {}).filter(([field]) => fields.includes(field as TField))
      ) as Partial<Record<TField, string>>;
      if (inline.target_branch !== undefined) {
        const branch = String(patch.target_branch ?? "");
        // The server's branch rules come back as one message; name the rule this value broke. Python counts more
        // characters as whitespace than JS, so when no client rule catches the value, keep the server's text.
        if (inline.target_branch.startsWith("Must be a branch name")) {
          const errorKey = getBranchErrorKey(branch);
          if (errorKey) inline.target_branch = t(errorKey);
        } else if (inline.target_branch.startsWith("Ensure this field has no more than"))
          inline.target_branch = t(`${I18N}.errors.branch_too_long`);
      }
      if (Object.keys(inline).length > 0) setFieldErrors((current) => ({ ...current, ...inline }));
      // Messages for keys with no field of their own (e.g. unknown keys) can only go in the toast, and so can
      // the text of any other failure (e.g. a 403 after losing the admin role).
      const toastMessage = errors
        ? Object.entries(errors)
            .filter(([field]) => !(field in inline))
            .map(([, message]) => message)
            .join(" ")
        : getServerMessage(error);
      setToast({ type: "error", title: t(`${I18N}.errors.save_failed`), message: toastMessage || undefined });
      return false;
    } finally {
      setPending(fields, false);
    }
  };

  const handleToggle = async (enabled: boolean) => {
    await save({ enabled }, t(enabled ? `${I18N}.toasts.enabled` : `${I18N}.toasts.disabled`));
    restoreFocus(switchRef.current, "[role='switch']");
  };

  const handleMergeRule = async (mergeRule: TGithubStateAutomationMergeRule) => {
    if (mergeRule === settings?.merge_rule) return;
    await save({ merge_rule: mergeRule }, t(`${I18N}.toasts.saved`));
    restoreFocus(mergeRuleRef.current, "[role='radio'][aria-checked='true']");
  };

  const branchValue = branchDraft ?? settings?.target_branch ?? "";

  const commitBranch = async () => {
    if (!settings || pendingFieldsRef.current.has("target_branch")) return;
    const branch = branchValue.trim();
    if (branch === settings.target_branch) {
      setBranchDraft(null);
      setFieldErrors((errors) => ({ ...errors, target_branch: undefined }));
      return;
    }
    const errorKey = getBranchErrorKey(branch);
    if (errorKey) {
      setFieldErrors((errors) => ({ ...errors, target_branch: t(errorKey) }));
      return;
    }
    if (await save({ target_branch: branch }, t(`${I18N}.toasts.saved`))) setBranchDraft(null);
  };

  const handleBranchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    void commitBranch();
  };

  const handleRetry = async () => {
    setIsRetrying(true);
    await Promise.all([mutate(), mutateStates()]);
    setIsRetrying(false);
  };

  const header = (control?: ReactNode) => (
    <div className="flex items-start justify-between gap-4 px-4 py-3">
      <div className="flex min-w-0 flex-col gap-1">
        <h3 id={titleId} className="text-h6-medium text-primary">
          {t(`${I18N}.title`)}
        </h3>
        {settings && (
          <p id={helperId} className="text-body-xs-regular text-tertiary">
            {t(settings.enabled ? `${I18N}.description_on` : `${I18N}.description_off`)}
          </p>
        )}
      </div>
      {control}
    </div>
  );

  if (isLoading || (!loadError && !statesError && (!settings || !projectStates))) {
    return (
      <Loader className="flex flex-col gap-2">
        <Loader.Item height="64px" />
        <Loader.Item height="240px" />
      </Loader>
    );
  }

  if (loadError || statesError || !settings) {
    return (
      <section aria-labelledby={titleId} className="rounded-md border border-subtle">
        {header()}
        <div className="flex flex-col items-center gap-3 border-t border-subtle py-10 text-center">
          <span className="grid size-11 place-items-center text-tertiary">
            <WarningTriangleOutline className="size-8" />
          </span>
          <div>
            <h6 className="text-14 font-medium">{t("common.something_went_wrong")}</h6>
            <p className="text-13 text-tertiary">{t(`${I18N}.errors.load_failed`)}</p>
          </div>
          <Button
            variant="ghost"
            size="sm"
            stretch="auto"
            label={t("workspace_settings.settings.github.retry")}
            onClick={() => void handleRetry()}
            loading={isRetrying}
          />
        </div>
      </section>
    );
  }

  const isBranchPending = pendingFields.has("target_branch");

  return (
    <section aria-labelledby={titleId} className="rounded-md border border-subtle" data-testid="state-automation">
      {header(
        <div ref={switchRef} className="flex shrink-0 items-center gap-2 pt-0.5">
          {pendingFields.has("enabled") && (
            <LoadingOutline className="size-3.5 animate-spin text-tertiary motion-reduce:animate-none" />
          )}
          <Switch
            size="md"
            checked={settings.enabled}
            onCheckedChange={(checked) => void handleToggle(checked)}
            disabled={pendingFields.has("enabled")}
            aria-label={t(`${I18N}.title`)}
            aria-describedby={helperId}
          />
        </div>
      )}

      <ul className="divide-y divide-subtle border-t border-subtle">
        {TRIGGERS.map(({ key, field }) => {
          const name = t(`${I18N}.triggers.${key}.name`);
          // A saved state that is gone (deleted) reads as "Do nothing"; the server clears it too.
          const value = stateOptions.find((option) => option.id === settings[field]) ?? doNothingOption;
          return (
            <StateAutomationTriggerRow
              key={key}
              name={name}
              description={t(`${I18N}.triggers.${key}.description`)}
              stateOptions={stateOptions}
              doNothingOption={doNothingOption}
              value={value}
              savedId={settings[field]}
              onChange={async (stateId) => {
                await save({ [field]: stateId }, t(`${I18N}.toasts.saved`));
              }}
              isPending={pendingFields.has(field)}
              error={fieldErrors[field]}
            />
          );
        })}
      </ul>

      <div
        ref={mergeRuleRef}
        className="border-t border-subtle px-4 py-4"
        aria-busy={pendingFields.has("merge_rule") || undefined}
      >
        <RadioGroupField<TGithubStateAutomationMergeRule>
          label={t(`${I18N}.merge_rule.label`)}
          name="merge_rule"
          size="lg"
          density="compact"
          value={settings.merge_rule}
          onValueChange={(value) => void handleMergeRule(value)}
          disabled={pendingFields.has("merge_rule")}
          error={fieldErrors.merge_rule}
        >
          <RadioGroupFieldOption value="all_linked" label={t(`${I18N}.merge_rule.all_linked`)} />
          <RadioGroupFieldOption
            value="closes_only"
            label={t(`${I18N}.merge_rule.closes_only`)}
            description={t(`${I18N}.merge_rule.closes_only_description`)}
          />
        </RadioGroupField>
      </div>

      <div className="border-t border-subtle px-4 py-4">
        <div className="max-w-sm">
          <InputField
            size="lg"
            orientation="vertical"
            name="target_branch"
            type="text"
            autoComplete="off"
            spellCheck={false}
            label={t(`${I18N}.target_branch.label`)}
            placeholder={t(`${I18N}.target_branch.placeholder`)}
            hint={t(`${I18N}.target_branch.hint`)}
            error={fieldErrors.target_branch}
            value={branchValue}
            onChange={(event) => {
              setBranchDraft(event.target.value);
              // Once a message shows, keep it in step with what is typed.
              if (fieldErrors.target_branch) {
                const errorKey = getBranchErrorKey(event.target.value.trim());
                setFieldErrors((errors) => ({ ...errors, target_branch: errorKey ? t(errorKey) : undefined }));
              }
            }}
            onBlur={() => void commitBranch()}
            onKeyDown={handleBranchKeyDown}
            readOnly={isBranchPending}
            aria-busy={isBranchPending || undefined}
            endIcon={
              isBranchPending ? (
                <LoadingOutline className="size-3.5 animate-spin text-tertiary motion-reduce:animate-none" />
              ) : undefined
            }
            data-testid="state-automation-target-branch"
          />
        </div>
      </div>
    </section>
  );
});

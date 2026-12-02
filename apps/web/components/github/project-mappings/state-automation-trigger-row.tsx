/**
 * Copyright (c) 2023-present Plane Software, Inc. and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 */

import { useRef } from "react";
import { LoadingOutline, MinusOutline } from "@makeplane/propel/icons";
// plane imports
import { StateGroupIcon } from "@plane/blocks/icons";
import { Select } from "@plane/blocks/select";
import { useTranslation } from "@plane/i18n";
import type { TStateGroups } from "@plane/types";

/** A project state, or "Do nothing" (no group, id `DO_NOTHING_ID`). */
export type TStateAutomationOption = {
  id: string;
  name: string;
  group?: TStateGroups;
  color?: string;
  order?: number;
};

export const DO_NOTHING_ID = "";

type Props = {
  name: string;
  description: string;
  /** The project's states, already in group order then sequence. */
  stateOptions: TStateAutomationOption[];
  doNothingOption: TStateAutomationOption;
  value: TStateAutomationOption;
  /** The state id the server holds; it can be a deleted state's, which `value` shows as "Do nothing". */
  savedId: string | null;
  /** Saves the trigger's target; `null` is "Do nothing". */
  onChange: (stateId: string | null) => Promise<void>;
  isPending: boolean;
  error?: string;
};

export function StateAutomationTriggerRow(props: Props) {
  const { name, description, stateOptions, doNothingOption, value, savedId, onChange, isPending, error } = props;
  const { t } = useTranslation();
  const controlRef = useRef<HTMLDivElement>(null);

  const handleChange = async (id: string) => {
    const stateId = id === DO_NOTHING_ID ? null : id;
    // Compared with the saved id, not the shown value: "Do nothing" over a deleted state still has to send null.
    if (isPending || stateId === savedId) return;
    await onChange(stateId);
    // The trigger is disabled while it saves, which drops its focus; give it back unless the user has moved on.
    window.setTimeout(() => {
      if (document.activeElement === document.body)
        controlRef.current?.querySelector<HTMLElement>("button:not(:disabled)")?.focus();
    });
  };

  return (
    <li
      className="grid grid-cols-1 gap-2 px-4 py-3 sm:grid-cols-[minmax(0,1fr)_220px] sm:items-center sm:gap-6"
      data-testid="state-automation-trigger"
    >
      <div className="flex min-w-0 flex-col gap-0.5">
        <span className="text-body-xs-medium text-primary">{name}</span>
        <span className="text-body-2xs-regular text-tertiary">{description}</span>
      </div>
      <div ref={controlRef} className="flex min-w-0 flex-col gap-1" aria-busy={isPending || undefined}>
        <Select<TStateAutomationOption>
          getValues={() => stateOptions}
          headerItems={[doNothingOption]}
          value={value}
          onChange={(id) => void handleChange(id)}
          getOptionValue={(option) => option.id}
          getOptionLabel={(option) => option.name}
          getOptionIcon={(option) =>
            option.group ? (
              <StateGroupIcon
                stateGroup={option.group}
                color={option.color}
                percentage={option.order}
                className="size-4 shrink-0"
              />
            ) : (
              <MinusOutline className="size-4 shrink-0 text-tertiary" />
            )
          }
          getOptionGroup={(option) => (option.group ? t(`workspace_projects.state.${option.group}`) : undefined)}
          placeholder={t("project_settings.github.state_automation.picker_label", { trigger: name })}
          pinSelected={false}
          contentSizing="anchor"
          disabled={isPending}
        >
          <Select.Trigger<TStateAutomationOption>
            variant="select-md"
            className="w-full"
            disabled={isPending}
            isEmpty={value.id === DO_NOTHING_ID}
            appendIcon={isPending ? <LoadingOutline className="animate-spin motion-reduce:animate-none" /> : undefined}
            data-testid="state-automation-picker"
          >
            <Select.Value />
          </Select.Trigger>
        </Select>
        {error && (
          <p role="alert" className="text-11 text-danger-primary">
            {error}
          </p>
        )}
      </div>
    </li>
  );
}

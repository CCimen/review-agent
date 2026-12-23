import { NumberInput } from "@astryxdesign/core/NumberInput";
import { Typeahead } from "@astryxdesign/core/Typeahead";
import type {
  SearchableItem,
  SearchSource,
} from "@astryxdesign/core/Typeahead";
import { useMemo, type ComponentProps, type InputHTMLAttributes } from "react";
import type { components } from "./api.generated";

type ProviderModel = components["schemas"]["ProviderModel"];

const maxJobs = 2_147_483_647;

export function JobLimitInput({
  value,
  onChange,
  ...props
}: Pick<
  ComponentProps<typeof NumberInput>,
  "label" | "description" | "size" | "isDisabled"
> & {
  value: number | null;
  onChange: (limit: number | null) => void;
}) {
  return (
    <NumberInput
      {...props}
      isIntegerOnly
      isRequired
      isWheelEnabled={false}
      min={1}
      max={maxJobs}
      value={value}
      onChange={(limit) => {
        // Keep keyboard steps, but never submit a value clamped on blur or Enter.
        if (value !== null) onChange(limit);
      }}
      status={
        value === null
          ? {
              type: "error",
              message: `Enter a whole number from 1 to ${maxJobs}.`,
            }
          : undefined
      }
      statusVariant="detached"
      {...({
        required: true,
        // NumberInput otherwise commits on blur. Protect a typed draft during refresh.
        onInput: (event) => {
          const text = event.currentTarget.value;
          const limit = Number(text);
          onChange(
            /^\d+$/.test(text) && limit >= 1 && limit <= maxJobs ? limit : null,
          );
        },
      } satisfies InputHTMLAttributes<HTMLInputElement>)}
    />
  );
}

type Provider = components["schemas"]["ModelProvider"];
export const defaultProvider: Provider = "openai-codex";
export const providerNames: Record<Provider, string> = {
  "openai-codex": "OpenAI Codex",
  anthropic: "Anthropic",
};
export const providerOptions = (Object.keys(providerNames) as Provider[]).map(
  (value) => ({ value, label: providerNames[value] }),
);

const effortNames: Record<
  components["schemas"]["DeploymentSettings"]["reasoning_effort"],
  string
> = {
  none: "None",
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra high",
  max: "Maximum",
  ultra: "Ultra",
};
export const effortOptions = Object.entries(effortNames).map(
  ([value, label]) => ({
    value,
    label,
  }),
);

export function effortLabel(value: string) {
  return effortOptions.find((option) => option.value === value)?.label ?? value;
}

/** Whether Hermes' model list for the account is loading, listed, or unavailable. */
type ModelListState = "loading" | "listed" | "unavailable";

const descriptions: Record<ModelListState, string> = {
  loading: "Loading the models Hermes lists for this account.",
  listed:
    "Suggestions are the models Hermes lists for this account. You can enter another exact model name; the provider accepts or rejects it when a review runs.",
  unavailable:
    "Hermes did not list models for this account. Enter the exact model name; the provider accepts or rejects it when a review runs.",
};

const MENU_ITEMS = 12;

function item(model: string): SearchableItem {
  return { id: model, label: model };
}

/**
 * Menu entries for a query, within the menu limit.
 *
 * An exact listed name comes first and a typed name Hermes does not list keeps
 * its "Use" entry, so the exact name stays selectable however many models match.
 */
export function modelSuggestions(
  models: readonly string[],
  query: string,
): SearchableItem[] {
  const name = query.trim();
  const others = models
    .filter(
      (model) =>
        model !== name && model.toLowerCase().includes(name.toLowerCase()),
    )
    .map(item);
  if (name === "") return others.slice(0, MENU_ITEMS);
  if (models.includes(name))
    return [item(name), ...others].slice(0, MENU_ITEMS);
  return [
    ...others.slice(0, MENU_ITEMS - 1),
    { id: name, label: `Use “${name}”` },
  ];
}

/**
 * Choose a review model by exact name, suggesting the models Hermes lists.
 *
 * Hermes' list is a picker catalog, not proof of account access: it may fall
 * back to a built-in catalog and always includes the configured model. So any
 * exact name can be chosen, the saved model always stays visible, and no other
 * model is substituted for it.
 */
export function ModelField({
  label,
  provider,
  value,
  onChange,
  listed,
  state,
  isDisabled,
}: {
  label: string;
  provider: string;
  value: string;
  onChange: (model: string) => void;
  listed: readonly ProviderModel[] | undefined;
  state: ModelListState;
  isDisabled?: boolean;
}) {
  const models = useMemo(
    () => [
      ...new Set(
        (listed ?? [])
          .filter((entry) => entry.provider === provider)
          .map((entry) => entry.model),
      ),
    ],
    [listed, provider],
  );
  const source = useMemo<SearchSource>(
    () => ({
      search: (query) => modelSuggestions(models, query),
      bootstrap: () => modelSuggestions(models, ""),
    }),
    [models],
  );
  return (
    <Typeahead
      key={provider}
      label={label}
      searchSource={source}
      value={value === "" ? null : item(value)}
      onChange={(selected) => onChange(selected?.id ?? "")}
      hasEntriesOnFocus={true}
      debounceMs={0}
      maxMenuItems={MENU_ITEMS}
      placeholder="Search or enter a model"
      emptySearchResultsText="Enter the exact model name."
      isRequired={true}
      isDisabled={isDisabled}
      description={descriptions[state]}
    />
  );
}

import { VStack } from "@astryxdesign/core/Layout";
import { Text } from "@astryxdesign/core/Text";
import { Typeahead, TypeaheadItem } from "@astryxdesign/core/Typeahead";
import type {
  SearchableItem,
  SearchSource,
} from "@astryxdesign/core/Typeahead";
import { useLayoutEffect, useMemo } from "react";
import type { components } from "./api.generated";

type ProviderModel = components["schemas"]["ProviderModel"];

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

const MENU_ITEMS = 12;
const LONG_MODEL_NAME = 16;

function item(model: string): SearchableItem {
  return { id: model, label: model };
}

// Enter accepts the highlighted row. Never substitute a prefix match for
// the exact name someone typed, even when it is missing from the catalog.
export function modelSuggestions(
  models: readonly string[],
  query: string,
): SearchableItem[] {
  const name = query.trim();
  const results: SearchableItem[] = [];
  if (name) {
    results.push(
      models.includes(name) ? item(name) : { id: name, label: `Use “${name}”` },
    );
  }
  const needle = name.toLowerCase();
  for (const model of models) {
    if (model === name || !model.toLowerCase().includes(needle)) continue;
    results.push(item(model));
    if (results.length === MENU_ITEMS) break;
  }
  return results;
}

function modelOption(option: SearchableItem) {
  // The custom name is already in the field. Wrap catalog names so variants
  // with the same prefix and suffix can be distinguished before selection.
  if (option.label !== option.id) return <TypeaheadItem item={option} />;
  return (
    <Text size="sm" style={{ overflowWrap: "anywhere" }}>
      {option.label}
    </Text>
  );
}

// Astryx asks once on focus. Replacing an empty catalog later does not
// restart that request. Only an untouched, focused field should wait.
function pendingBootstrap() {
  let resolve: ((items: SearchableItem[]) => void) | undefined;
  function finish(items: SearchableItem[] = []) {
    resolve?.(items);
    resolve = undefined;
  }
  return {
    wait() {
      finish();
      return new Promise<SearchableItem[]>((done) => { resolve = done; });
    },
    finish,
  };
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
  // Keep the label and instructions stable while the user is typing.
  // Astryx links the warning below the control to the input.
  const showWarning = state === "unavailable" || (state === "listed" && models.length === 0);
  const pending = useMemo(pendingBootstrap, [provider]);
  useLayoutEffect(() => {
    if (isDisabled || state === "unavailable") pending.finish();
    else if (state === "listed") pending.finish(modelSuggestions(models, ""));
  }, [pending, state, models, isDisabled]);
  const source = useMemo<SearchSource>(
    () => ({
      search: (query) => modelSuggestions(models, query),
      bootstrap: () =>
        state === "loading" ? pending.wait() : modelSuggestions(models, ""),
      cancel: pending.finish,
    }),
    [models, pending, state],
  );
  return (
    <VStack
      gap={0}
      onBlurCapture={() => pending.finish()}
      onKeyDownCapture={(event) => {
        if (event.key === "Escape" && !event.nativeEvent.isComposing) pending.finish();
      }}
    >
      <Typeahead
        key={provider}
        label={label}
        searchSource={source}
        value={value === "" ? null : item(value)}
        onChange={(selected) => onChange(selected?.id ?? "")}
        hasEntriesOnFocus={true}
        debounceMs={0}
        maxMenuItems={MENU_ITEMS}
        renderItem={modelOption}
        placeholder="Search or enter a model"
        emptySearchResultsText="Enter the exact model name."
        isRequired={true}
        isDisabled={isDisabled}
        description="Type the exact name and press Enter or select Use. The provider checks access when a review runs."
        status={showWarning ? {
          type: "warning",
          message: models.length > 0
            ? "Suggestions may be outdated."
            : "No suggestions for this provider.",
        } : undefined}
      />
      {!showWarning && (
        <VStack padding={2}>
          <Text type="supporting">
            {state === "loading"
              ? "Loading model suggestions…"
              : models.length === 1 ? "1 model listed" : models.length + " models listed"}
          </Text>
        </VStack>
      )}
      {value.length > LONG_MODEL_NAME && (
        <Text type="supporting" style={{ overflowWrap: "anywhere" }}>
          Selected model · {value}
        </Text>
      )}
    </VStack>
  );
}

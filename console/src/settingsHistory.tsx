import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Dialog } from "@astryxdesign/core/Dialog";
import { Grid } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { read } from "./api";
import { useScope } from "./scope";
import {
  changes, disableDocumentation, fieldLabels,
  type Page, type Revision, type SettingsDraft,
} from "./settingsFields";
import { Freshness, time } from "./ui";

function SettingValue({ label, value }: { label: string; value: SettingsDraft[keyof SettingsDraft] }) {
  return (
    <Grid columns={{ minWidth: 118, max: 2, repeat: "fit" }} gap={1}>
      <Text type="supporting">{label}</Text>
      <Text style={{ overflowWrap: "anywhere" }}>
        {typeof value === "boolean" ? (value ? "On" : "Off") : value === "" || value == null ? "Empty" : value}
      </Text>
    </Grid>
  );
}

export function SettingsChanges({ saved, next, label, draft }: {
  saved: Page;
  next: SettingsDraft;
  label: string;
  draft?: SettingsDraft;
}) {
  const keys = changes(saved.settings, next, draft);
  return (
    <VStack gap={4}>
      {!keys.length && <Text>The values already match.</Text>}
      {saved.settings.documentation_review_enabled && !next.documentation_review_enabled && (
        <Banner status="warning" title="Documentation reviews will stop" description={disableDocumentation} />
      )}
      {keys.map(key => (
        <VStack gap={2} key={key}>
          <Heading level={3}>{fieldLabels.get(key) ?? key}</Heading>
          <Grid columns={{ minWidth: 168, max: draft ? 3 : 2, repeat: "fit" }} gap={3}>
            <SettingValue label={saved.revision ? `Saved · ${saved.revision}` : "Environment"} value={saved.settings[key]} />
            {draft && <SettingValue label="Your draft" value={draft[key]} />}
            <SettingValue label={label} value={next[key]} />
          </Grid>
        </VStack>
      ))}
    </VStack>
  );
}

function newerSettings(known: Page, candidate: Page) {
  if (candidate.revision !== known.revision)
    return candidate.revision > known.revision ? candidate : known;
  // Restarts append observations without changing the revision. The server
  // returns the last 50 starts, newest first, on every history page.
  if (candidate.startup_loads === known.startup_loads) return known;
  for (const [index, start] of candidate.startup_loads.entries()) {
    const prior = known.startup_loads[index];
    if (!prior) return candidate;
    const delta = Date.parse(start.loaded_at) - Date.parse(prior.loaded_at);
    if (delta) return delta > 0 ? candidate : known;
  }
  return known;
}

export function useSettingsKey() {
  const { current } = useScope();
  return ["deployment-settings", current.id, current.access_revision] as const;
}

export function useSettingsHistory(first: Page) {
  const client = useQueryClient();
  const queryKey = useSettingsKey();
  const [before, setBefore] = useState<number | null>(null);
  const older = useQuery({
    enabled: before !== null,
    networkMode: "always",
    refetchOnReconnect: true,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryKey: [...queryKey, before],
    queryFn: ({ signal }) =>
      read<Page>(`/api/settings?before_id=${before}`, signal),
  });
  // The cursor applies only to history rows. Every page includes the live settings.
  // Returning to General can remount the editor while the first page is still cached.
  const history = before === null ? first : older.data;
  const [newest, setNewest] = useState(() =>
    client.getQueriesData<Page>({ queryKey }).reduce(
      (known, [, page]) => page ? newerSettings(known, page) : known, first,
    ),
  );
  const current = newerSettings(newest, first);
  const latest = history && history !== first ? newerSettings(current, history) : current;
  if (latest !== newest) setNewest(latest);
  return { latest, history, before, setBefore, older };
}

export function SettingsHistory({ pages, data, draft, disabled, onLoad }: {
  pages: ReturnType<typeof useSettingsHistory>;
  data: Page;
  draft?: SettingsDraft;
  disabled: boolean;
  onLoad: (saved: Page, target: Revision) => void;
}) {
  const actionSize = useMediaQuery("(pointer: coarse)") ? "lg" : "md";
  const [preview, setPreview] = useState<{ saved: Page; target: Revision } | null>(null);
  const changed = preview && preview.saved.revision !== data.revision;
  const { before, setBefore, older, history } = pages;
  return (
    <VStack gap={4} as="section">
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <Heading level={2}>Settings history</Heading>
      </HStack>
      <VStack gap={4}>
        {before !== null && <Freshness query={older} interval={false} />}
        {history?.history.map((revision) => (
          <HStack gap={3} wrap="wrap" vAlign="center" key={revision.id}>
            <VStack gap={3}>
              <strong>Revision {revision.id}</strong>
              <Text as="p">{revision.reason}</Text>
              <Text color="secondary">
                {time(revision.created_at)} · {revision.actor}
              </Text>
            </VStack>
            <Button
              label={`Compare revision ${revision.id}`}
              size={actionSize}
              variant="secondary"
              type="button"
              isDisabled={revision.id === data.revision || disabled}
              onFocus={event => event.currentTarget.scrollIntoView({ block: "nearest" })}
              onClick={() => setPreview({ saved: data, target: revision })}
            />
          </HStack>
        ))}
        <Dialog
          isOpen={!!preview}
          aria-labelledby="compare-settings-title"
          onOpenChange={open => { if (!open) setPreview(null); }}
          width={600}
          padding={4}
        >
          {preview && (
            <VStack gap={4}>
              <Heading level={2} id="compare-settings-title" tabIndex={-1} data-autofocus>
                Compare revision {preview.target.id}
              </Heading>
              {changed ? (
                <Text role="alert">Settings changed. Cancel and compare again to see the latest values.</Text>
              ) : (
                <>
                  <Text>
                    {draft ? "This replaces your unsaved edits. " : ""}
                    Changes apply only when you save settings.
                  </Text>
                  <SettingsChanges
                    saved={preview.saved}
                    next={preview.target.settings}
                    label={`Revision ${preview.target.id}`}
                    draft={draft}
                  />
                </>
              )}
              <Grid columns={{ minWidth: 180, max: 2, repeat: "fit" }} gap={3}>
                <Button type="button" size={actionSize} label="Cancel" onClick={() => setPreview(null)} />
                <Button
                  type="button"
                  size={actionSize}
                  variant={draft ? "destructive" : "primary"}
                  label={draft ? "Replace draft" : "Load into editor"}
                  isDisabled={!!changed || disabled}
                  onClick={() => {
                    onLoad(preview.saved, preview.target);
                    setPreview(null);
                  }}
                />
              </Grid>
            </VStack>
          )}
        </Dialog>
        {history?.history.length === 0 && (
          <Text as="p" color="secondary">
            Saving a policy creates its first revision.
          </Text>
        )}
        <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
          <Button
            label={"Newest"}
            variant="secondary"
            type="button"
            isDisabled={before === null}
            onClick={() => setBefore(null)}
          />
          <Button
            label={"Older"}
            variant="secondary"
            type="button"
            isDisabled={!history?.next_before_id}
            onClick={() => setBefore(history?.next_before_id ?? null)}
          />
        </HStack>
      </VStack>
    </VStack>
  );
}

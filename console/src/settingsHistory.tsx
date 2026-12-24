import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Dialog } from "@astryxdesign/core/Dialog";
import { Grid } from "@astryxdesign/core/Grid";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Heading, Text } from "@astryxdesign/core/Text";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { APIError, isTemporaryFailure, read } from "./api";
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

function latestStarts(known: Page, candidate: Page) {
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

type Snapshot = Page & { readOrder: number; historyDefaultsRevision: string };
let nextRead = 0;

async function readPage(path: string, signal: AbortSignal): Promise<Snapshot> {
  // A slow reconnect must not supersede a later request for the same revision.
  const readOrder = ++nextRead;
  const request = AbortSignal.any([signal, AbortSignal.timeout(15_000)]);
  const page = await read<Page>(path, request).catch(error => {
    if (request.reason?.name === "TimeoutError")
      throw new Error("Review settings took too long to load.");
    throw error;
  });
  // A save updates the live settings in this cache, not the historical rows.
  return { ...page, readOrder, historyDefaultsRevision: page.defaults_revision };
}

function newerSettings(known: Snapshot, page: Snapshot): Snapshot {
  const newer = page.revision === known.revision
    ? page.readOrder > known.readOrder
    : page.revision > known.revision;
  const settings = newer ? page : known;
  const starts = latestStarts(known, page).startup_loads;
  return starts === settings.startup_loads ? settings : { ...settings, startup_loads: starts };
}

export function useSettingsHistory() {
  const client = useQueryClient();
  const { current } = useScope();
  const access = current.access_revision;
  const ownerKey = ["deployment-settings", current.id] as const;
  const queryKey = [...ownerKey, access] as const;
  // Every history page carries the live settings. A denied read or save
  // invalidates all of them, even if the account recheck is unavailable.
  function onDenied(error: unknown, failedCursor?: number | null) {
    if (!(error instanceof APIError) || ![401, 403].includes(error.status)) return;
    for (const page of client.getQueryCache().findAll({ queryKey })) {
      // Let the failing request report its own error and recheck the account.
      if (failedCursor != null && page.queryKey[queryKey.length] === failedCursor) continue;
      page.reset();
      page.setState({ status: "error", error });
    }
  }
  const query = useQuery({
    queryKey,
    networkMode: "always",
    refetchOnReconnect: true,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryFn: ({ signal }) => readPage("/api/settings", signal),
  });
  const [newest, setNewest] = useState<{ access: number; saved: Snapshot }>();
  const denied = query.error && !isTemporaryFailure(query.error);
  // A failed refetch retains cached data. A later outage cannot undo a denial.
  const first = denied || (query.error && newest?.access !== access) ? undefined : query.data;
  const [before, setBefore] = useState<number | null>(null);
  const older = useQuery({
    enabled: !!first && before !== null,
    networkMode: "always",
    refetchOnReconnect: true,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    queryKey: [...queryKey, before],
    queryFn: async ({ signal }) => {
      try {
        return await readPage(`/api/settings?before_id=${before}`, signal);
      } catch (error) {
        if (!signal.aborted) onDenied(error, before);
        throw error;
      }
    },
  });
  // The cursor applies only to history rows. Every page includes the live settings.
  // Returning to General can remount the editor while the first page is still cached.
  const history = before === null ? first : older.data;
  if (first) {
    const saved = newest?.access === access
      ? newerSettings(newest.saved, first)
      : client.getQueriesData<Snapshot>({ queryKey }).reduce(
          (known, [, page]) => page ? newerSettings(known, page) : known, first,
        );
    const latest = history && history !== first ? newerSettings(saved, history) : saved;
    if (newest?.saved !== latest) setNewest({ access, saved: latest });
  } else if (newest && denied) {
    // Keep the same owner's editor mounted during revalidation, never after denial.
    setNewest(undefined);
    setBefore(null);
  }
  return { query, ownerKey, onDenied, access, ready: !!first, latest: newest?.saved, history, before, setBefore, older };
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
  const { before, setBefore, older, history } = pages;
  const staleHistory = !!history && history.historyDefaultsRevision !== data.defaults_revision;
  const visible = before === null ? pages.query : older;
  const target = preview && history?.history.find(row => row.id === preview.target.id);
  const changed = preview && (
    !target || staleHistory || preview.saved.revision !== data.revision ||
    preview.saved.defaults_revision !== data.defaults_revision ||
    changes(data.settings, preview.saved.settings).length > 0 ||
    changes(target.settings, preview.target.settings).length > 0
  );
  return (
    <VStack gap={4} as="section">
      <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
        <Heading level={2}>Settings history</Heading>
      </HStack>
      <VStack gap={4}>
        {before !== null && <Freshness query={older} interval={false} />}
        {staleHistory && (
          <Banner
            status="warning"
            title="History uses different environment defaults"
            description="Refresh this page of history before comparing revisions."
            endContent={<Button label="Refresh history" isLoading={visible.isFetching} onClick={() => void visible.refetch()} />}
          />
        )}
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
              isDisabled={revision.id === data.revision || disabled || staleHistory}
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

import { Banner } from "@astryxdesign/core/Banner";
import { Button } from "@astryxdesign/core/Button";
import { Center } from "@astryxdesign/core/Center";
import type { DateRange } from "@astryxdesign/core/DateRangeInput";
import type { ISODateTimeString } from "@astryxdesign/core/DateTimeInput";
import { EmptyState } from "@astryxdesign/core/EmptyState";
import { useMediaQuery } from "@astryxdesign/core/hooks";
import { HStack, VStack } from "@astryxdesign/core/Layout";
import { Link as AstryxLink } from "@astryxdesign/core/Link";
import { Selector } from "@astryxdesign/core/Selector";
import { Skeleton } from "@astryxdesign/core/Skeleton";
import { StatusDot } from "@astryxdesign/core/StatusDot";
import { Heading, Text } from "@astryxdesign/core/Text";
import { VisuallyHidden } from "@astryxdesign/core/VisuallyHidden";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { Check, Copy as CopyIcon } from "lucide-react";
import type { ComponentProps, ReactNode } from "react";
import { useEffect, useRef, useState } from "react";
import {
  useSearchParams,
  type NavigateOptions,
  type SetURLSearchParams,
} from "react-router-dom";
import { APIError, read, type BuildInfo } from "./api";

export function useBuildInfo() {
  return useQuery({
    queryKey: ["build-info"],
    queryFn: ({ signal }) => read<BuildInfo>("/api/version", signal),
    staleTime: 60_000,
    refetchInterval: false,
  });
}

export function dateTimeValue(date: Date): ISODateTimeString {
  return date.toISOString().slice(0, 16) as ISODateTimeString;
}

/** Astryx's numeric editor exposes invalid drafts through aria-invalid.
 * Keep those drafts from submitting the previously committed value. */
export function Form({ children, onSubmit, ...props }: ComponentProps<"form">) {
  return (
    <form
      {...props}
      onSubmit={(event) => {
        const invalid = event.currentTarget.querySelector<HTMLElement>(
          '[aria-invalid="true"]',
        );
        if (invalid) {
          event.preventDefault();
          invalid.focus();
          return;
        }
        onSubmit?.(event);
      }}
    >
      <VStack gap={4}>{children}</VStack>
    </form>
  );
}

/** A filter that applies as the reader types, rather than waiting for a button
 *  they have to find. The URL stays the source of truth, so the field keeps a
 *  local draft until typing settles; `apply` should replace the history entry
 *  so one search does not fill the back button with every keystroke.
 *
 *  The draft follows the URL when it changes elsewhere — a link, the back
 *  button — but not when it changes because this field just applied, which
 *  would strip a space the reader had typed in the meantime. */
export function useLiveSearch(
  current: string,
  apply: (value: string) => void,
  delay = 250,
) {
  const [draft, setDraft] = useState(current);
  const latest = useRef(apply);
  latest.current = apply;
  const applied = useRef(current);
  useEffect(() => {
    if (current === applied.current) return;
    applied.current = current;
    setDraft(current);
  }, [current]);
  useEffect(() => {
    const value = draft.trim();
    if (value === current) return;
    const timer = setTimeout(() => {
      applied.current = value;
      latest.current(value);
    }, delay);
    return () => clearTimeout(timer);
  }, [draft, current, delay]);
  return {
    draft,
    setDraft,
    /** Apply now, for a reader who presses Enter rather than waiting. */
    flush: () => {
      const value = draft.trim();
      if (value === current) return;
      applied.current = value;
      apply(value);
    },
  };
}

export type ReportPeriod = { days: string } | { start: string; end: string };

// Both lists require an exact owner/name. Empty clears the filter, null keeps it.
export function repositoryFilter(draft: string) {
  const value = draft.trim();
  return !value || /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(value)
    ? value
    : null;
}

export function useFilters() {
  return reportFilters(...useSearchParams());
}

export function reportFilters(params: URLSearchParams, setParams: SetURLSearchParams) {
  const days = [7, 30, 90].includes(Number(params.get("days")))
    ? Number(params.get("days"))
    : 30;
  // Keep a partial range invalid so the server can reject it explicitly.
  const period: ReportPeriod =
    params.has("start") || params.has("end")
      ? { start: params.get("start") ?? "", end: params.get("end") ?? "" }
      : { days: String(days) };
  const update = (
    values: Record<string, string>,
    options?: NavigateOptions,
  ) => {
    const next = new URLSearchParams(params);
    next.delete("before_id");
    next.delete("offset");
    if ("days" in values) {
      next.delete("start");
      next.delete("end");
    }
    if (values.start || values.end) next.delete("days");
    for (const [key, draft] of Object.entries(values)) {
      const value = key === "repository" ? repositoryFilter(draft) : draft;
      if (value === null) return;
      value ? next.set(key, value) : next.delete(key);
    }
    setParams(next, { preventScrollReset: true, ...options });
  };
  return { params, period, update };
}

export const number = new Intl.NumberFormat();
const dateTime = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
});
const dayOnly = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});

export const time = (value: string | null | undefined) =>
  value ? dateTime.format(new Date(value)) : "—";

export const day = (value: string) => dayOnly.format(new Date(value));

/** Whole seconds read as noise on a sub-second measurement and as false
 *  precision on a long one, so the unit follows the magnitude. */
export function duration(seconds: number | null | undefined) {
  if (seconds === null || seconds === undefined) return null;
  if (seconds < 1) return `${seconds.toFixed(2)} s`;
  const rounded = Math.round(seconds);
  if (rounded < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
  if (rounded < 3600) {
    const minutes = Math.floor(rounded / 60);
    const rest = rounded % 60;
    return rest ? `${minutes} min ${rest} s` : `${minutes} min`;
  }
  const roundedMinutes = Math.round(seconds / 60);
  const hours = Math.floor(roundedMinutes / 60);
  const minutes = roundedMinutes % 60;
  return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
}

/** How long ago, for heartbeats and queue ages where the absolute timestamp
 *  matters less than the gap. */
export function since(value: string | null | undefined, now = Date.now()) {
  if (!value) return null;
  const seconds = Math.max(0, Math.round((now - Date.parse(value)) / 1000));
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${seconds} seconds ago`;
  if (seconds < 3600) {
    const minutes = Math.floor(seconds / 60);
    return `${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  }
  if (seconds < 86400) {
    const hours = Math.floor(seconds / 3600);
    return `${hours} hour${hours === 1 ? "" : "s"} ago`;
  }
  const days = Math.floor(seconds / 86400);
  return `${days} day${days === 1 ? "" : "s"} ago`;
}

/** Recorded causes are stored as tokens. Operators still need the token to
 *  grep logs, but "review_failed" is not an answer to "why did this fail?".
 *  One sentence per code the backend writes to a run; a test keeps this list
 *  complete against the backend's failure codes. */
const failureSentences: Record<string, string> = {
  review_failed: "The review did not finish",
  stale_timeout: "The review stopped responding and was marked stale",
  snapshot_superseded: "The pull request changed during the review",
  review_deliver_error: "The review failed while it was being delivered",
  unexpected_review_deliver_failure:
    "The review failed unexpectedly while it was being delivered",
  github_diff_406: "GitHub could not render this pull request's diff",
  job_retry_exhausted: "The review worker used all its retry attempts",
  job_execution_failed: "The review worker hit an error it could not retry",
  publication_attempts_exhausted: "The publisher used all its delivery attempts",
  operator_cancelled: "An operator cancelled the review",
  review_contract_changed: "The reviewer was upgraded after this review was queued",
  pr_not_open: "The pull request was closed or merged",
  documentation_disabled: "Documentation review was switched off",
  documentation_ineligible:
    "The pull request no longer qualifies for documentation review",
  base_sha_changed: "The base branch moved before the result was posted",
  head_sha_changed: "New commits arrived before the result was posted",
  finding_decisions_changed:
    "A decision on a finding changed before the result was posted",
  finding_groups_changed: "A newer review regrouped the findings first",
};
export const failureSentence = (code: string) =>
  code
    ? (failureSentences[code] ?? code.replaceAll("_", " "))
    : "No cause recorded";

/** Request IDs, commit SHAs and worker IDs exist to be pasted into another
 *  tool. Selecting a wrapped <code> by hand is the friction this removes.
 *
 *  The value stays plain text beside an icon-only button rather than inside
 *  it, so a chip, a pill and an underline do not stack on one token. The
 *  icon swaps to a check on success and the change is
 *  announced for readers who cannot see it. */
export function Copy({
  value,
  children,
  label,
}: {
  value: string;
  children: ReactNode;
  label: string;
}) {
  const [status, setStatus] = useState<"idle" | "copied" | "failed">("idle");
  const done = status === "copied";
  useEffect(() => {
    if (!done) return;
    const timer = setTimeout(() => setStatus("idle"), 1600);
    return () => clearTimeout(timer);
  }, [done]);
  if (typeof navigator === "undefined" || !navigator.clipboard)
    return <>{children}</>;
  const iconProps = { size: "1em", "aria-hidden": true } as const;
  return (
    <HStack as="span" gap={1} vAlign="center" className="console-inline">
      {children}
      <Button
        type="button"
        variant="ghost"
        size="sm"
        isIconOnly
        label={done ? `${label} copied` : `Copy ${label}`}
        tooltip={done ? "Copied" : `Copy ${label}`}
        icon={done ? <Check {...iconProps} /> : <CopyIcon {...iconProps} />}
        onClick={() => {
          setStatus("idle");
          void navigator.clipboard
            .writeText(value)
            .then(() => setStatus("copied"))
            .catch(() => setStatus("failed"));
        }}
      />
      <VisuallyHidden>
        <Text as="span" role="status">
          {done ? `${label} copied to clipboard` : ""}
        </Text>
      </VisuallyHidden>
      {status === "failed" && (
        <Text as="span" role="status" type="supporting">
          Could not copy. Select the value to copy it manually.
        </Text>
      )}
    </HStack>
  );
}

/** The console could not draw the page.
 *
 *  A console tab is often left open across a deployment, and the next click
 *  into a lazily loaded page asks for a file that release no longer serves.
 *  Reloading fetches the current one. The reader is told what to do rather
 *  than being handed the framework's own stack trace. */
export function RenderFailure() {
  return (
    <main>
      <Center minHeight="100dvh" padding={6}>
        <VStack gap={4} width="100%" maxWidth={440}>
          <Banner
            status="error"
            title="This page could not be displayed"
            description="The console may have been updated while this tab was open. Reloading loads the current version. If it happens again, report it with the address of this page."
            endContent={
              <Button label="Reload" onClick={() => window.location.reload()} />
            }
          />
        </VStack>
      </Center>
    </main>
  );
}

/** A save that worked. The check is the cue the copy control already uses, so
 *  "this just succeeded" looks the same across the console, and the line
 *  enters rather than appearing out of nowhere beneath the button. */
export function Saved({ children }: { children: string }) {
  return (
    <HStack
      as="span"
      gap={2}
      vAlign="center"
      role="status"
      className="console-confirm"
    >
      <Check size="1em" aria-hidden="true" className="console-success" />
      <Text>{children}</Text>
    </HStack>
  );
}

/** GitHub is another site. Its links leave the console, so they open in a new
 *  tab and say so, which keeps a half-read review on screen. The router's
 *  link would carry the reader away from it instead. */
export function ExternalLink({
  href,
  children,
}: {
  href: string;
  children: ReactNode;
}) {
  return (
    <AstryxLink href={href} target="_blank" rel="noreferrer">
      {children}
      <VisuallyHidden> (opens in a new tab)</VisuallyHidden>
    </AstryxLink>
  );
}

/** A figure the deployment does not record is unknown, never zero. */
export function Unknown({ children = "Not recorded" }: { children?: string }) {
  return <Text color="secondary">{children}</Text>;
}

export function Stat({
  label,
  value,
  hint,
  attention,
}: {
  label: string;
  /** `null` states that the deployment holds no record of this figure.
   *  `undefined` means the answer has not arrived yet, which is a
   *  different claim and must not be printed as "Not recorded". */
  value: number | string | null | undefined;
  hint?: ReactNode;
  attention?: boolean;
}) {
  const pending = value === undefined;
  const missing = value === null;
  const text =
    typeof value === "number"
      ? number.format(value)
      : (value ?? "Not recorded");
  return (
    <VStack gap={2}>
      <HStack gap={2} vAlign="center">
        {attention && value ? (
          <StatusDot
            variant="error"
            label="Needs attention"
            aria-hidden="true"
          />
        ) : null}
        <Text color="secondary">{label}</Text>
      </HStack>
      {pending ? (
        // The shimmer occupies the line box the figure will take, so the
        // tile does not shift when the answer lands.
        <HStack height={34} vAlign="center" role="status" aria-label={`${label}, loading`}>
          <Skeleton width={72} height={24} radius={2} />
        </HStack>
      ) : (
        <Text
          size="2xl"
          weight="semibold"
          hasTabularNumbers
          maxLines={typeof value === "number" ? 4 : undefined}
          color={missing ? "secondary" : "primary"}
        >
          {text}
        </Text>
      )}
      {hint ? <Text type="supporting">{hint}</Text> : null}
    </VStack>
  );
}

/** Explanatory prose sits inside a readable measure. The console body runs to
 *  1180 CSS pixels on a wide screen, which is roughly twice a comfortable line
 *  length, so notes that span it become hard to track back to the next line. */
export function Prose({ children }: { children: ReactNode }) {
  return <VStack maxWidth={620}>{children}</VStack>;
}

export function Section({
  title,
  description,
  children,
  actions,
}: {
  title: string;
  description?: ReactNode;
  children: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <VStack as="section" gap={4}>
      <HStack gap={4} hAlign="between" vAlign="start" wrap="wrap">
        <VStack gap={1}>
          <Heading level={2}>{title}</Heading>
          {description ? <Text color="secondary">{description}</Text> : null}
        </VStack>
        {actions}
      </HStack>
      {children}
    </VStack>
  );
}

// Calendar dates include the last day. The API excludes the end instant.
// Links with more precise timestamps remain exact until a date is picked.
const dayMs = 86_400_000;

function calendarDates(period: ReportPeriod): DateRange | null {
  if ("days" in period) return null;
  const start = Date.parse(period.start);
  const end = Date.parse(period.end);
  if (!(start < end) || start % dayMs || end % dayMs) return null;
  return {
    start: new Date(start).toISOString().slice(0, 10) as DateRange["start"],
    end: new Date(end - dayMs).toISOString().slice(0, 10) as DateRange["end"],
  };
}

export function calendarFilter(
  period: ReportPeriod,
  update: (period: ReportPeriod) => void,
) {
  return {
    value: calendarDates(period),
    onChange(range: DateRange | null) {
      if (!range) return update({ days: "30" });
      update({
        start: new Date(range.start).toISOString(),
        end: new Date(Date.parse(range.end) + dayMs).toISOString(),
      });
    },
  };
}

const utcDay = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeZone: "UTC",
});

export function rangeLabel(start: string, end: string) {
  return calendarDates({ start, end })
    ? `${utcDay.formatRange(new Date(start), new Date(Date.parse(end) - dayMs))} UTC`
    : `${time(start)} until ${time(end)}`;
}

export function Period({
  period,
  showDates = true,
  change,
}: {
  period: ReportPeriod;
  showDates?: boolean;
  change: (value: string) => void;
}) {
  const small = useMediaQuery("(max-width: 374px)");
  const custom = "start" in period;
  const valid = custom && Date.parse(period.start) < Date.parse(period.end);
  return (
    <Selector
      label="Reporting period"
      description={
        custom && showDates
          ? valid
            ? rangeLabel(period.start, period.end)
            : "Invalid range. Select another period."
          : undefined
      }
      value={custom ? "custom" : period.days}
      onChange={change}
      presentation="adaptive"
      options={[
        ...(custom
          ? [{ value: "custom", label: "Custom range", disabled: true }]
          : []),
        { value: "7", label: small ? "7 days" : "Last 7 days" },
        { value: "30", label: small ? "30 days" : "Last 30 days" },
        { value: "90", label: small ? "90 days" : "Last 90 days" },
      ]}
    />
  );
}

/** Pair a heading or result count with its refresh time. Errors need the full row. */
export function ResultsHeader<T>({
  query,
  children,
}: {
  query: UseQueryResult<T, Error>;
  children: ReactNode;
}) {
  return (
    <HStack gap={2} hAlign="between" wrap="wrap" vAlign="center">
      {children}
      <VStack width={query.isError ? "100%" : undefined}>
        <Freshness query={query} />
      </VStack>
    </HStack>
  );
}

export function Freshness<T>({
  query,
  interval = 10,
  quiet,
  showingData = !!query.data,
}: {
  query: UseQueryResult<T, Error>;
  interval?: number | false;
  quiet?: boolean;
  showingData?: boolean;
}) {
  if (quiet && !query.isError && !query.isPending) return null;
  return (
    <VStack gap={2}>
      {query.isError ? (
        <Banner
          status="error"
          title={query.error.message || "Could not connect to Review Agent."}
          description={
            showingData
              ? "The last available data is still shown below."
              : undefined
          }
          endContent={
            query.error instanceof APIError && query.error.status === 401 ? (
              <Button
                label="Reload to sign in"
                onClick={() => window.location.reload()}
              />
            ) : (
              <Button label="Retry" onClick={() => void query.refetch()} />
            )
          }
        />
      ) : (
        <Text type="supporting" role={query.isPending ? "status" : undefined}>
          {query.isPending
            ? "Loading…"
            : `Updated ${time(new Date(query.dataUpdatedAt).toISOString())}${interval ? ` · refreshes every ${interval} seconds` : ""}`}
        </Text>
      )}
    </VStack>
  );
}

/** Holds the space a list will take while its first answer is on the way, so
 *  the page does not grow by a table's height the moment it lands. The rows
 *  are announced once, as one status, rather than as a run of shimmers. */
export function Loading({ rows = 5, label }: { rows?: number; label: string }) {
  return (
    <VStack gap={3} role="status" aria-label={label} width="100%">
      {Array.from({ length: rows }, (_, index) => (
        <Skeleton key={index} height={44} radius={2} index={index} />
      ))}
    </VStack>
  );
}

export function Empty({
  title = "Nothing to show",
  level = 2,
  children,
}: {
  title?: string;
  level?: 2 | 3;
  children: ReactNode;
}) {
  return (
    <VStack gap={3} role="status" maxWidth={560} hAlign="center" width="100%">
      <EmptyState
        title={title}
        headingLevel={level}
        isCompact
        description={typeof children === "string" ? children : undefined}
      />
      {typeof children !== "string" ? (
        <Text color="secondary">{children}</Text>
      ) : null}
    </VStack>
  );
}

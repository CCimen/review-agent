import { VStack } from "@astryxdesign/core/Layout";
import { Link } from "@astryxdesign/core/Link";
import { List, ListItem } from "@astryxdesign/core/List";
import { ProgressBar } from "@astryxdesign/core/ProgressBar";
import {
  Table,
  pixel,
  proportional,
  type TableColumn,
} from "@astryxdesign/core/Table";
import { Text } from "@astryxdesign/core/Text";
import { useRef, type RefObject } from "react";
import type { UsageReport, UsageRow } from "../api";
import { ScopedAnchor } from "../scope";
import { Unknown, number, time } from "../ui";

export const groupings = [
  { value: "team", label: "Teams", noun: "teams", column: "Team" },
  {
    value: "repository",
    label: "Repositories",
    noun: "repositories",
    column: "Repository",
  },
  {
    value: "requester",
    label: "GitHub users",
    noun: "GitHub users",
    column: "GitHub user",
  },
] as const;
const percent = new Intl.NumberFormat(undefined, {
  style: "percent",
  maximumFractionDigits: 1,
});
export function TokenReports({
  row,
  table = false,
}: {
  row: UsageRow | UsageReport["totals"];
  table?: boolean;
}) {
  function coverage(reports: number, total: number, unit: string) {
    const ratio = `${number.format(reports)} of ${number.format(total)} ${unit}${total === 1 ? "" : "s"}`;
    return "groups" in row
      ? `${ratio} (${percent.format(reports / total)})`
      : ratio;
  }

  return (
    <VStack as="span" gap={0.5}>
      <Text type="supporting" hasTabularNumbers>
        {row.started_attempts
          ? (table ? "" : "Tokens reported for ") +
            coverage(row.reported_attempts, row.started_attempts, "job attempt")
          : "No job attempts"}
      </Text>
      <Text type="supporting" hasTabularNumbers>
        {row.model_starts
          ? (table ? "" : "and ") +
            coverage(row.reported_model_starts, row.model_starts, "model start")
          : "No model starts recorded"}
      </Text>
    </VStack>
  );
}

export function groupDetails(
  row: UsageRow | UsageReport["totals"],
  dimension?: UsageReport["dimension"],
) {
  const details = [];
  if (dimension !== "repository")
    details.push(
      `${number.format(row.repository_count)} ${row.repository_count === 1 ? "repository" : "repositories"}`,
    );
  if (dimension !== "requester")
    details.push(
      `${number.format(row.requester_count)} known GitHub ${row.requester_count === 1 ? "user" : "users"}`,
    );
  return details.join(" · ");
}

export function UsageRows({
  data,
  hasDetails,
  grouping,
  compact,
  offset,
  params,
}: {
  data: UsageReport;
  hasDetails: boolean;
  grouping: (typeof groupings)[number];
  compact: boolean;
  offset: number;
  params: URLSearchParams;
}) {
  const { dimension } = data;
  function groupHref(row: UsageRow) {
    const next = new URLSearchParams();
    if (dimension === "team" && row.team_id !== null) {
      next.set("dimension", "repository");
      next.set("team_id", String(row.team_id));
    } else if (dimension === "repository" && row.repository) {
      next.set("dimension", "requester");
      next.set("repository", row.repository);
    } else if (dimension === "requester" && row.requester) {
      if (hasDetails) {
        next.set("view", "requests");
        next.set("start", data.window_start);
        next.set("end", data.window_end);
      } else {
        next.set("dimension", "repository");
      }
      next.set("requester", row.requester);
    } else {
      return undefined;
    }
    if (params.has("sort")) next.set("sort", data.sort);
    for (const key of ["repository", "requester"]) {
      const current = params.get(key);
      if (current && !next.has(key)) next.set(key, current);
    }
    return `/usage?${next}`;
  }

  function share(row: UsageRow) {
    return data.totals.requests
      ? percent.format(row.requests / data.totals.requests)
      : "—";
  }

  // The selected metric uses the whole filtered report as its scale, even
  // on subsequent pages. The adjacent numbers are the accessible equivalent.
  function bar(row: UsageRow) {
    const value = row[data.sort];
    const total = data.totals[data.sort];
    if (value === null || !total) return null;
    return (
      <VStack gap={1} aria-hidden="true">
        <ProgressBar
          label="Share of total"
          isLabelHidden
          value={value}
          max={total}
        />
      </VStack>
    );
  }

  if (compact)
    return (
      <List hasDividers aria-label={`${grouping.label} ranked by usage`}>
        {data.items.map((row) => (
          <UsageItem
            key={row.key}
            row={row}
            dimension={dimension}
            href={groupHref(row)}
            share={share(row)}
          />
        ))}
      </List>
    );
  const columns: TableColumn<UsageRow>[] = [
    {
      key: "label",
      header:
        dimension === "admission_team"
          ? "Team at request time"
          : grouping.column,
      width: proportional(1, { minWidth: 186 }),
      renderCell: (row) => (
        <VStack gap={1}>
          <GroupName row={row} href={groupHref(row)} />
          <Text type="supporting">{groupDetails(row, dimension)}</Text>
        </VStack>
      ),
    },
    {
      key: "requests",
      header: "Requests",
      width: pixel(120),
      renderCell: (row) => (
        <VStack gap={1}>
          <Text weight="medium" hasTabularNumbers>
            {number.format(row.requests)}
          </Text>
          <Text type="supporting">{share(row)} of total</Text>
          {data.sort === "requests" && bar(row)}
        </VStack>
      ),
    },
    {
      key: "total_tokens",
      header: "Recorded tokens",
      width: pixel(144),
      renderCell: (row) =>
        row.total_tokens === null ? (
          <Unknown />
        ) : (
          <VStack gap={1}>
            <Text hasTabularNumbers>{number.format(row.total_tokens)}</Text>
            {data.sort === "total_tokens" && !!data.totals.total_tokens && (
              <>
                <Text type="supporting">
                  {percent.format(row.total_tokens / data.totals.total_tokens)}{" "}
                  of total
                </Text>
                {bar(row)}
              </>
            )}
          </VStack>
        ),
    },
    {
      key: "reported_attempts",
      header: "Token reporting",
      width: pixel(155),
      renderCell: (row) => <TokenReports row={row} table />,
    },
    {
      key: "last_request_at",
      header: "Last start",
      width: pixel(198),
      renderCell: (row) => (
        <VStack gap={1}>
          <ActivitySummary row={row} />
          {data.sort === "manual_requests" && bar(row)}
        </VStack>
      ),
    },
    {
      key: "published_requests",
      header: "Outcomes",
      width: pixel(132),
      renderCell: (row) => (
        <VStack gap={1}>
          <Text hasTabularNumbers>
            {number.format(row.published_requests)} published
          </Text>
          {data.sort === "published_requests" && bar(row)}
          <Text type="supporting">
            {number.format(row.failed_requests)} failed
          </Text>
        </VStack>
      ),
    },
  ];

  return (
    <Table
      aria-label={`${grouping.label} ranked by usage`}
      data={data.items}
      columns={
        hasDetails
          ? columns
          : columns.filter((column) => column.key !== "last_request_at")
      }
      idKey="key"
      hasHover
      dividers="rows"
      verticalAlign="top"
      rowCount={data.totals.groups}
      rowIndexStart={offset + 1}
    />
  );
}

function ActivitySummary({ row }: { row: UsageRow }) {
  if (!row.last_request_at) return <Unknown />;
  return (
    <>
      <time dateTime={row.last_request_at}>{time(row.last_request_at)}</time>
      <Text type="supporting">
        {number.format(row.active_days)} active{" "}
        {row.active_days === 1 ? "day" : "days"} ·{" "}
        {number.format(row.manual_requests)} manual
      </Text>
    </>
  );
}

function GroupName({
  row,
  href,
  link,
}: {
  row: UsageRow;
  href: string | undefined;
  link?: RefObject<HTMLAnchorElement | null>;
}) {
  return href ? (
    <Link as={ScopedAnchor} ref={link} href={href} maxLines={6}>
      {row.label}
    </Link>
  ) : (
    <Text weight="medium" maxLines={6}>
      {row.label}
    </Text>
  );
}

function UsageItem({
  row,
  href,
  share,
  dimension,
}: {
  row: UsageRow;
  href: string | undefined;
  share: string;
  dimension: UsageReport["dimension"];
}) {
  const link = useRef<HTMLAnchorElement>(null);
  return (
    <ListItem
      interactiveRef={href ? link : undefined}
      label={
        <VStack as="span">
          <GroupName row={row} href={href} link={link} />
        </VStack>
      }
      description={
        <VStack gap={2}>
          <Text type="supporting">{groupDetails(row, dimension)}</Text>
          {row.last_request_at && (
            <Text type="supporting">
              Last start {time(row.last_request_at)} · {row.active_days} active{" "}
              {row.active_days === 1 ? "day" : "days"} ·{" "}
              {number.format(row.manual_requests)} manual
            </Text>
          )}
          <Text hasTabularNumbers maxLines={6}>
            {number.format(row.requests)}{" "}
            {row.requests === 1 ? "request" : "requests"} ({share}) ·{" "}
            {row.total_tokens === null
              ? "Tokens not recorded"
              : `${number.format(row.total_tokens)} tokens`}
          </Text>
          <TokenReports row={row} />
          <Text type="supporting">
            {number.format(row.published_requests)} published ·{" "}
            {number.format(row.failed_requests)} failed
          </Text>
        </VStack>
      }
    />
  );
}

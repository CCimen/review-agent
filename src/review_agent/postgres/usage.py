"""Administrative usage by request period, within current repository scope."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal, LiteralString

import psycopg
from psycopg import sql
from psycopg.rows import TupleRow, class_row

from ..domain.review import ReviewPurpose, ReviewStatus
from .history import ReviewUsage
from .team_access import AccessScope, repository_source


UsageDimension = Literal["team", "admission_team", "repository", "requester"]
UsageSort = Literal["requests", "manual_requests", "total_tokens", "published_requests"]


@dataclass(frozen=True, slots=True)
class UsageWindow:
    start: datetime
    end: datetime
    now: datetime
    repository: str | None = None
    requester: str | None = None
    purpose: ReviewPurpose | None = None

    def parameters(self) -> dict[str, object]:
        return {
            "start": self.start,
            "end": self.end,
            "repository": self.repository,
            "purpose": self.purpose.value if self.purpose else None,
            "requester": self.requester.lower() if self.requester else None,
        }


@dataclass(frozen=True, slots=True)
class UsageMetrics(ReviewUsage):
    requests: int
    manual_requests: int
    active_days: int
    last_request_at: datetime | None
    published_requests: int
    failed_requests: int
    repository_count: int
    requester_count: int
    unknown_requester_requests: int
    model_starts: int
    reported_model_starts: int


@dataclass(frozen=True, slots=True)
class UsageTotals(UsageMetrics):
    groups: int
    manual_requester_count: int


@dataclass(frozen=True, slots=True)
class UsageRow(UsageMetrics):
    key: str
    label: str
    team_id: int | None
    repository: str | None
    requester: str | None


@dataclass(frozen=True, slots=True)
class UsageReport:
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    dimension: UsageDimension
    sort: UsageSort
    totals: UsageTotals
    items: tuple[UsageRow, ...]
    has_more: bool


@dataclass(frozen=True, slots=True)
class UsageRequest:
    id: int
    repository: str
    pr_number: int
    purpose: ReviewPurpose
    run_status: ReviewStatus
    requester: str | None
    started_at: datetime
    trigger_kind: Literal["manual", "automatic", "check_rerun", "unknown"]
    promoted: bool
    trigger_comment_id: str | None
    total_tokens: int | None
    started_attempts: int
    reported_attempts: int


@dataclass(frozen=True, slots=True)
class UsageRequestPage:
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    items: tuple[UsageRequest, ...]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class UnmatchedGrant:
    key: str
    repository: str
    requester: str
    granted_at: datetime
    checked_since: datetime


@dataclass(frozen=True, slots=True)
class UnmatchedGrantPage:
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    items: tuple[UnmatchedGrant, ...]
    next_cursor: str | None


# The selected team always scopes current repositories. Attribution is separate:
# only the admission breakdown uses the team captured with the review subject.
_CURRENT_TEAM = sql.SQL("""
    LEFT JOIN review_agent.team_repositories ownership ON ownership.repository_id = repo.id
    LEFT JOIN review_agent.teams team ON team.id = ownership.team_id
""")
_ADMISSION_TEAM = sql.SQL("""
    JOIN review_agent.review_subjects subject ON subject.id = run.review_subject_id
    LEFT JOIN review_agent.teams team ON team.id = subject.admission_team_id
""")

# A pull event has a sender too. An explicit command promoting that automatic
# run does not change its original trigger or create a second run.
_TRIGGER = sql.SQL("""
    coalesce(admission.trigger_kind,
        CASE WHEN run.trigger_comment_id IS NOT NULL THEN 'manual' ELSE 'unknown' END)
""")
_MANUAL_KINDS = sql.SQL("('manual', 'check_rerun')")

# Count job leases independently: a worker can stop before reaching the model.
# The full join keeps older reports without starts and starts without reports.
# Each source has at most one row per (job_id, lease_generation).
_REQUESTS = sql.SQL("""
    WITH cohort AS MATERIALIZED (
        SELECT run.id, run.status, run.started_at, repo.id AS repository_id,
            repo.full_name AS repository, {columns},
            lower(nullif(btrim(run.trigger_user), '')) AS requester,
            {trigger} AS trigger_kind
        FROM review_agent.review_runs run
        JOIN review_agent.pull_requests pr ON pr.id = run.pull_request_id
        JOIN {repositories} repo ON repo.id = pr.repository_id
        LEFT JOIN review_agent.documentation_admissions admission ON admission.review_run_id = run.id
        {joins}
        WHERE run.started_at >= %(start)s AND run.started_at < %(end)s
          AND (%(repository)s::text IS NULL OR lower(repo.full_name) = lower(%(repository)s))
          AND (%(purpose)s::text IS NULL OR run.purpose = %(purpose)s)
          AND (%(requester)s::text IS NULL
               OR lower(nullif(btrim(run.trigger_user), '')) = %(requester)s)
        {page}
    ), jobs AS MATERIALIZED (
        SELECT job.id, job.review_run_id, job.lease_generation
        FROM review_agent.review_jobs job
        JOIN cohort ON cohort.id = job.review_run_id
    ), claims AS (
        SELECT review_run_id, sum(lease_generation)::bigint AS started_attempts
        FROM jobs GROUP BY review_run_id
    ), reports AS (
        SELECT job.review_run_id, usage.job_id, usage.lease_generation,
            usage.prompt_tokens, usage.completion_tokens, usage.total_tokens
        FROM jobs job JOIN review_agent.review_attempt_usage usage ON usage.job_id = job.id
    ), starts AS (
        SELECT job.review_run_id, execution.job_id, execution.lease_generation
        FROM jobs job JOIN review_agent.model_executions execution ON execution.job_id = job.id
    ), attempts AS (
        SELECT review_run_id, count(reports.job_id) AS reported_attempts,
            count(starts.job_id) AS model_starts,
            count(reports.job_id) FILTER (WHERE starts.job_id IS NOT NULL) AS reported_model_starts,
            sum(prompt_tokens)::bigint AS prompt_tokens,
            sum(completion_tokens)::bigint AS completion_tokens,
            sum(total_tokens)::bigint AS total_tokens
        FROM reports FULL JOIN starts USING (review_run_id, job_id, lease_generation)
        GROUP BY review_run_id
    ), requests AS (
        SELECT cohort.*, claims.started_attempts, attempts.reported_attempts,
            attempts.model_starts, attempts.reported_model_starts,
            attempts.prompt_tokens, attempts.completion_tokens, attempts.total_tokens
        FROM cohort
        LEFT JOIN claims ON claims.review_run_id = cohort.id
        LEFT JOIN attempts ON attempts.review_run_id = cohort.id
    )
""")

_METRICS = sql.SQL("""
    count(*) AS requests,
    count(*) FILTER (WHERE trigger_kind IN {manual}) AS manual_requests,
    count(DISTINCT (started_at AT TIME ZONE 'UTC')::date) AS active_days,
    max(started_at) AS last_request_at,
    count(*) FILTER (WHERE published) AS published_requests,
    count(*) FILTER (WHERE status = 'failed') AS failed_requests,
    count(DISTINCT repository_id) AS repository_count,
    count(DISTINCT requester) AS requester_count,
    count(*) FILTER (WHERE requester IS NULL) AS unknown_requester_requests,
    coalesce(sum(started_attempts), 0)::bigint AS started_attempts,
    coalesce(sum(reported_attempts), 0)::bigint AS reported_attempts,
    coalesce(sum(model_starts), 0)::bigint AS model_starts,
    coalesce(sum(reported_model_starts), 0)::bigint AS reported_model_starts,
    sum(prompt_tokens)::bigint AS prompt_tokens,
    sum(completion_tokens)::bigint AS completion_tokens,
    sum(total_tokens)::bigint AS total_tokens
""").format(manual=_MANUAL_KINDS)


def usage(
    connection: psycopg.Connection[TupleRow],
    *,
    scope: AccessScope,
    window: UsageWindow,
    dimension: UsageDimension,
    sort: UsageSort,
    search: str,
    offset: int,
    limit: int,
) -> UsageReport:
    dimensions: dict[UsageDimension, tuple[LiteralString, ...]] = {
        "team": (
            "coalesce('team:' || team_id::text, 'unassigned')",
            "coalesce(team_name, 'Unassigned repositories')",
            "team_id",
            "NULL::text",
            "NULL::text",
        ),
        "admission_team": (
            "coalesce('admission_team:' || team_id::text, 'unknown_admission_team')",
            "coalesce(team_name, 'Unknown team at admission')",
            "team_id",
            "NULL::text",
            "NULL::text",
        ),
        "repository": (
            "'repository:' || repository_id::text",
            "repository",
            "team_id",
            "repository",
            "NULL::text",
        ),
        "requester": (
            "coalesce('user:' || requester, 'unknown')",
            "coalesce(requester, 'Unknown requester')",
            "NULL::bigint",
            "NULL::text",
            "requester",
        ),
    }
    key, label, team_id, repository_column, requester_column = dimensions[dimension]
    team_join = _ADMISSION_TEAM if dimension == "admission_team" else _CURRENT_TEAM
    requests = _REQUESTS.format(
        repositories=repository_source(scope),
        columns=sql.SQL("team.id AS team_id, team.name AS team_name, (pub.posted_at IS NOT NULL) AS published"),
        trigger=_TRIGGER,
        joins=team_join + sql.SQL("LEFT JOIN review_agent.publications pub ON pub.review_run_id = run.id"),
        page=sql.SQL(""),
    )
    matching = sql.SQL(
        " FROM requests WHERE position(lower(%(search)s) IN lower({label})) > 0 "
    ).format(label=sql.SQL(label))
    parameters = {
        **window.parameters(),
        "search": search,
        "offset": offset,
        "limit": limit + 1,
    }
    # A generic plan can underestimate the filtered cohort and choose a costly
    # nested loop. Plan both queries for the current filters on every call.
    with connection.cursor(row_factory=class_row(UsageTotals)) as cursor:
        totals = cursor.execute(
            requests
            + sql.SQL("""
                SELECT count(DISTINCT {key}) AS groups, {metrics},
                    count(DISTINCT requester) FILTER (WHERE trigger_kind IN {manual})
                        AS manual_requester_count
            """).format(
                key=sql.SQL(key), metrics=_METRICS, manual=_MANUAL_KINDS,
            )
            + matching,
            parameters,
            prepare=False,
        ).fetchone()
    assert totals is not None
    with connection.cursor(row_factory=class_row(UsageRow)) as cursor:
        rows = cursor.execute(
            requests
            + sql.SQL("""
                SELECT {key} AS key, {label} AS label, {team_id} AS team_id,
                    {repository} AS repository, {requester} AS requester, {metrics}
            """).format(
                key=sql.SQL(key),
                label=sql.SQL(label),
                team_id=sql.SQL(team_id),
                repository=sql.SQL(repository_column),
                requester=sql.SQL(requester_column),
                metrics=_METRICS,
            )
            + matching
            + sql.SQL("""
                GROUP BY 1, 2, 3, 4, 5
                ORDER BY {sort} DESC NULLS LAST, key
                LIMIT %(limit)s OFFSET %(offset)s
            """).format(sort=sql.Identifier(sort)),
            parameters,
            prepare=False,
        ).fetchall()
    return UsageReport(
        window.now, window.start, window.end, dimension, sort, totals, tuple(rows[:limit]), len(rows) > limit
    )


def _cursor_id(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 9223372036854775807:
        raise ValueError("Invalid usage cursor")
    return int(value)


def usage_requests(
    connection: psycopg.Connection[TupleRow],
    *,
    scope: AccessScope,
    window: UsageWindow,
    cursor: str | None,
    limit: int,
) -> UsageRequestPage:
    """Page the cohort before joining jobs and reports, including split reviews."""
    parameters = window.parameters()
    parameters["limit"] = limit + 1
    before = sql.SQL("")
    if cursor is not None:
        timestamp, _, run_id = cursor.partition("|")
        try:
            started_at = datetime.fromisoformat(timestamp)
            if started_at.utcoffset() is None:
                raise ValueError
            parameters["before"] = started_at.astimezone(timezone.utc)
        except (ValueError, OverflowError) as exc:
            raise ValueError("Invalid usage cursor") from exc
        parameters["before_id"] = _cursor_id(run_id)
        before = sql.SQL("AND (run.started_at, run.id) < (%(before)s, %(before_id)s) ")
    requests = _REQUESTS.format(
        repositories=repository_source(scope),
        columns=sql.SQL("""pr.number AS pr_number, run.purpose, run.trigger_comment_id::text,
                           (admission.promoted_delivery_id IS NOT NULL) AS promoted"""),
        trigger=_TRIGGER,
        joins=sql.SQL(""),
        page=before + sql.SQL("ORDER BY run.started_at DESC, run.id DESC LIMIT %(limit)s"),
    )
    with connection.cursor(row_factory=class_row(UsageRequest)) as result:
        rows = result.execute(
            requests + sql.SQL("""
                SELECT id, repository, pr_number, purpose, status AS run_status, requester, started_at,
                       trigger_kind, promoted, trigger_comment_id, total_tokens,
                       coalesce(started_attempts, 0) AS started_attempts,
                       coalesce(reported_attempts, 0) AS reported_attempts
                FROM requests ORDER BY started_at DESC, id DESC
            """),
            parameters,
            prepare=False,
        ).fetchall()
    items = tuple(
        replace(row, purpose=ReviewPurpose(row.purpose), run_status=ReviewStatus(row.run_status))
        for row in rows[:limit]
    )
    next_cursor = f"{items[-1].started_at.isoformat()}|{items[-1].id}" if len(rows) > limit else None
    return UsageRequestPage(window.now, window.start, window.end, items, next_cursor)


def unmatched_grants(
    connection: psycopg.Connection[TupleRow],
    *,
    scope: AccessScope,
    window: UsageWindow,
    cursor: str | None,
    limit: int,
) -> UnmatchedGrantPage:
    """Current explicit grants with no retained start matching this repository and login."""
    parameters = window.parameters()
    parameters.update(now=window.now, limit=limit + 1, repo_id=0, user_id=0)
    if cursor is not None:
        repo_id, _, user_id = cursor.partition("|")
        parameters.update(repo_id=_cursor_id(repo_id), user_id=_cursor_id(user_id))
    # Grants use stable GitHub IDs, but historical code runs retain only logins.
    # A grant applies to one repo, even if the same login used another repo.
    rows = connection.execute(
        sql.SQL("""
            SELECT repo.full_name, granted.github_login, granted.granted_at,
                   granted.repository_id, granted.github_user_id
            FROM review_agent.repository_review_requesters granted
            JOIN {repositories} repo ON repo.id = granted.repository_id
            WHERE (granted.repository_id, granted.github_user_id) > (%(repo_id)s, %(user_id)s)
              AND granted.granted_at < %(end)s AND granted.granted_at <= %(now)s
              AND (%(repository)s::text IS NULL OR lower(repo.full_name) = lower(%(repository)s))
              AND (%(requester)s::text IS NULL OR lower(granted.github_login) = %(requester)s)
              AND NOT EXISTS (
                  SELECT 1 FROM review_agent.pull_requests pr
                  JOIN review_agent.review_runs run ON run.pull_request_id = pr.id
                  LEFT JOIN review_agent.documentation_admissions admission ON admission.review_run_id = run.id
                  WHERE pr.repository_id = granted.repository_id
                    AND run.started_at >= greatest(%(start)s, granted.granted_at)
                    AND run.started_at < %(end)s
                    AND (%(purpose)s::text IS NULL OR run.purpose = %(purpose)s)
                    AND lower(btrim(run.trigger_user)) = lower(granted.github_login)
                    AND {trigger} IN {manual}
              )
            ORDER BY granted.repository_id, granted.github_user_id LIMIT %(limit)s
        """).format(repositories=repository_source(scope), trigger=_TRIGGER, manual=_MANUAL_KINDS),
        parameters,
        prepare=False,
    ).fetchall()
    items = tuple(
        UnmatchedGrant(f"{repo_id}|{user_id}", repository, login, granted, max(window.start, granted))
        for repository, login, granted, repo_id, user_id in rows[:limit]
    )
    next_cursor = items[-1].key if len(rows) > limit else None
    return UnmatchedGrantPage(window.now, window.start, window.end, items, next_cursor)

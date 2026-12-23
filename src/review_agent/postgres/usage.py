"""Administrative usage by request period, within current repository scope."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, LiteralString

import psycopg
from psycopg import sql
from psycopg.rows import TupleRow, class_row

from ..domain.review import ReviewPurpose
from .history import ReviewUsage
from .team_access import AccessScope, repository_source


UsageDimension = Literal["team", "admission_team", "repository", "requester"]
UsageSort = Literal["requests", "total_tokens", "published_requests"]


@dataclass(frozen=True, slots=True)
class UsageMetrics(ReviewUsage):
    requests: int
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

# Count job leases independently: a worker can stop before reaching the model.
# The full join keeps older reports without starts and starts without reports.
# Each source has at most one row per (job_id, lease_generation).
_REQUESTS = sql.SQL("""
    WITH cohort AS MATERIALIZED (
        SELECT run.id, run.status, repo.id AS repository_id,
            repo.full_name AS repository, team.id AS team_id, team.name AS team_name,
            lower(nullif(btrim(run.trigger_user), '')) AS requester,
            (pub.posted_at IS NOT NULL) AS published
        FROM review_agent.review_runs run
        JOIN review_agent.pull_requests pr ON pr.id = run.pull_request_id
        JOIN {repositories} repo ON repo.id = pr.repository_id
        {team_join}
        LEFT JOIN review_agent.publications pub ON pub.review_run_id = run.id
        WHERE run.started_at >= %(start)s AND run.started_at < %(end)s
          AND (%(repository)s::text IS NULL OR lower(repo.full_name) = lower(%(repository)s))
          AND (%(purpose)s::text IS NULL OR run.purpose = %(purpose)s)
          AND (%(requester)s::text IS NULL
               OR lower(nullif(btrim(run.trigger_user), '')) = %(requester)s)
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
""")


def usage(
    connection: psycopg.Connection[TupleRow],
    *,
    scope: AccessScope,
    start: datetime,
    end: datetime,
    now: datetime,
    dimension: UsageDimension,
    sort: UsageSort,
    repository: str | None,
    search: str,
    offset: int,
    limit: int,
    purpose: ReviewPurpose | None = None,
    requester: str | None = None,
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
    # The grouping's own requester expression; the filter value is read before
    # this line rebinds the name.
    key, label, team_id, repository_column, requester_column = dimensions[dimension]
    requested_by = requester.lower() if requester else None
    requests = _REQUESTS.format(
        repositories=repository_source(scope),
        team_join=_ADMISSION_TEAM if dimension == "admission_team" else _CURRENT_TEAM,
    )
    matching = sql.SQL(
        " FROM requests WHERE position(lower(%(search)s) IN lower({label})) > 0 "
    ).format(label=sql.SQL(label))
    parameters = {
        "start": start,
        "end": end,
        "repository": repository,
        "purpose": purpose.value if purpose is not None else None,
        # Logins are recorded as written and compared in lower case, the same
        # form the requester grouping keys on.
        "requester": requested_by,
        "search": search,
        "offset": offset,
        "limit": limit + 1,
    }
    # A generic plan can underestimate the filtered cohort and choose a costly
    # nested loop. Plan both queries for the current filters on every call.
    with connection.cursor(row_factory=class_row(UsageTotals)) as cursor:
        totals = cursor.execute(
            requests
            + sql.SQL("SELECT count(DISTINCT {key}) AS groups, {metrics}").format(
                key=sql.SQL(key), metrics=_METRICS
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
        now, start, end, dimension, sort, totals, tuple(rows[:limit]), len(rows) > limit
    )

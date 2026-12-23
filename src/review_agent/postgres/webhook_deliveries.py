"""Durable PostgreSQL intake and fenced processing for GitHub webhooks.

The next processor slice consumes the lease interface defined here. A delivery
GUID makes transport replay idempotent; a redelivery with a new GUID is a new
delivery and downstream effects must keep their own business identity.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
import json
import re
from typing import TypeAlias, cast
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import TupleRow, class_row
from psycopg.types.json import Jsonb

from ..domain.review import JsonObject, JsonValue, ReviewPurpose
from . import documentation_reviews


class WebhookDeliveryError(ValueError):
    """A webhook-delivery operation violates its durable contract."""


class NormalizedPayloadTooLarge(WebhookDeliveryError):
    """The resumable envelope exceeds its durable storage/privacy guard."""


class DeliveryNotFound(WebhookDeliveryError):
    """The requested webhook delivery does not exist."""


class DeliveryConflict(WebhookDeliveryError):
    """A delivery GUID was reused for a different transport payload."""

    current_delivery: "WebhookDelivery"

    def __init__(self, current_delivery: "WebhookDelivery") -> None:
        super().__init__("delivery GUID conflicts with the stored event or payload")
        self.current_delivery = current_delivery


class DeliveryLeaseLost(WebhookDeliveryError):
    """A processor no longer owns the exact live delivery generation."""

    current_delivery: "WebhookDelivery"

    def __init__(self, current_delivery: "WebhookDelivery") -> None:
        super().__init__("webhook delivery lease is no longer current")
        self.current_delivery = current_delivery


class CommandCategory(StrEnum):
    REVIEW = "review"
    FEEDBACK = "feedback"
    INSTALLATION = "installation"
    REPOSITORY_ACCESS = "repository_access"
    IGNORED = "ignored"


class DeliveryStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    ACCEPTED = "accepted"
    IGNORED = "ignored"
    REJECTED = "rejected"
    FAILED = "failed"


class TerminalStatus(StrEnum):
    ACCEPTED = "accepted"
    IGNORED = "ignored"
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DeliveryDefinition:
    delivery_guid: str
    event: str
    action: str | None
    payload_sha256: str
    provider_installation_id: int | None
    provider_repository_id: int | None
    repository_full_name: str | None
    command_category: CommandCategory
    normalized_schema_version: int
    normalized_payload: JsonObject


@dataclass(frozen=True, slots=True)
class WebhookDelivery:
    id: int
    delivery_guid: str
    event: str
    action: str | None
    payload_sha256: str
    provider_installation_id: int | None
    provider_repository_id: int | None
    repository_full_name: str | None
    command_category: CommandCategory
    normalized_schema_version: int
    normalized_payload: dict[str, JsonValue] | None
    status: DeliveryStatus
    attempt_count: int
    max_attempts: int
    available_at: datetime
    lease_owner: str | None
    lease_generation: int
    lease_expires_at: datetime | None
    last_heartbeat_at: datetime | None
    failure_code: str | None
    failure_actor: str | None
    completed_by: str | None
    received_at: datetime
    started_at: datetime | None
    processed_at: datetime | None
    review_purpose: str = "code"
    pr_number: int | None = None
    automatic_documentation: bool = False


@dataclass(frozen=True, slots=True)
class _DeliveryRow:
    id: int
    delivery_guid: str
    event: str
    action: str | None
    payload_sha256: str
    provider_installation_id: int | None
    provider_repository_id: int | None
    repository_full_name: str | None
    command_category: str
    normalized_schema_version: int
    normalized_payload: object | None
    status: str
    attempt_count: int
    max_attempts: int
    available_at: datetime
    lease_owner: str | None
    lease_generation: int
    lease_expires_at: datetime | None
    last_heartbeat_at: datetime | None
    failure_code: str | None
    failure_actor: str | None
    completed_by: str | None
    received_at: datetime
    started_at: datetime | None
    processed_at: datetime | None
    review_purpose: str = "code"
    pr_number: int | None = None
    automatic_documentation: bool = False


@dataclass(frozen=True, slots=True)
class RegisteredDelivery:
    delivery: WebhookDelivery


@dataclass(frozen=True, slots=True)
class DuplicateDelivery:
    delivery: WebhookDelivery


DeliveryRegistration: TypeAlias = RegisteredDelivery | DuplicateDelivery


_EVENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_FAILURE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_DELIVERY_COLUMNS = """
    id, delivery_guid::text AS delivery_guid, event_name AS event, action,
    payload_sha256, provider_installation_id, provider_repository_id,
    repository_full_name, command_category, normalized_schema_version,
    normalized_payload, status, attempt_count, max_attempts, available_at,
    lease_owner, lease_generation, lease_expires_at, last_heartbeat_at,
    failure_code, failure_actor, completed_by, received_at, started_at,
    processed_at, review_purpose, pr_number, automatic_documentation
"""
_QUALIFIED_DELIVERY_COLUMNS = """
    delivery.id, delivery.delivery_guid::text AS delivery_guid,
    delivery.event_name AS event, delivery.action, delivery.payload_sha256,
    delivery.provider_installation_id, delivery.provider_repository_id,
    delivery.repository_full_name, delivery.command_category,
    delivery.normalized_schema_version, delivery.normalized_payload,
    delivery.status, delivery.attempt_count, delivery.max_attempts,
    delivery.available_at, delivery.lease_owner, delivery.lease_generation,
    delivery.lease_expires_at, delivery.last_heartbeat_at,
    delivery.failure_code, delivery.failure_actor, delivery.completed_by,
    delivery.received_at, delivery.started_at, delivery.processed_at,
    delivery.review_purpose, delivery.pr_number, delivery.automatic_documentation
"""
# The normalized envelope must be enough to resume large repository-access
# events but must never become a raw webhook archive. This independent 1 MiB
# storage/privacy ceiling is not an ingress or review-size throughput cap.
NORMALIZED_PAYLOAD_MAX_BYTES = 1_048_576


def _require_transaction(connection: psycopg.Connection[TupleRow]) -> None:
    if connection.info.transaction_status != TransactionStatus.INTRANS:
        raise WebhookDeliveryError(
            "webhook-delivery operations require an active transaction"
        )


def _integer(value: object, *, field: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise WebhookDeliveryError(f"{field} must be at least {minimum}")
    return value


def _optional_positive(value: int | None, *, field: str) -> int | None:
    if value is None:
        return None
    return _integer(value, field=field, minimum=1)


def _bounded_text(
    value: object,
    *,
    field: str,
    maximum: int,
    pattern: re.Pattern[str] | None = None,
) -> str:
    if not isinstance(value, str):
        raise WebhookDeliveryError(f"{field} must be text")
    normalized = value.strip()
    if (
        not normalized
        or "\x00" in normalized
        or len(normalized) > maximum
        or (pattern is not None and pattern.fullmatch(normalized) is None)
    ):
        raise WebhookDeliveryError(f"{field} is invalid")
    return normalized


def _optional_text(
    value: str | None,
    *,
    field: str,
    maximum: int,
    pattern: re.Pattern[str] | None = None,
) -> str | None:
    if value is None:
        return None
    return _bounded_text(value, field=field, maximum=maximum, pattern=pattern)


def _actor(value: str, *, field: str) -> str:
    return _bounded_text(value, field=field, maximum=120)


def _failure_code(value: str) -> str:
    return _bounded_text(
        value,
        field="failure_code",
        maximum=64,
        pattern=_FAILURE_CODE_RE,
    )


def _normalized_payload(value: JsonObject) -> dict[str, JsonValue]:
    try:
        encoded = json.dumps(
            value,
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        decoded = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise WebhookDeliveryError(
            "normalized_payload must contain finite JSON values"
        ) from exc
    if not isinstance(decoded, dict):
        raise WebhookDeliveryError("normalized_payload must be an object")
    if len(encoded) > NORMALIZED_PAYLOAD_MAX_BYTES:
        raise NormalizedPayloadTooLarge(
            "normalized_payload exceeds the storage guard"
        )
    return cast(dict[str, JsonValue], decoded)


def _definition(
    definition: DeliveryDefinition,
) -> tuple[
    str,
    str,
    str | None,
    str,
    int | None,
    int | None,
    str | None,
    CommandCategory,
    int,
    dict[str, JsonValue],
]:
    try:
        delivery_guid = str(UUID(definition.delivery_guid.strip()))
    except (AttributeError, ValueError) as exc:
        raise WebhookDeliveryError("delivery_guid must be a UUID") from exc
    event = _bounded_text(
        definition.event.lower(), field="event", maximum=64, pattern=_EVENT_RE
    )
    action = _optional_text(
        definition.action.lower() if definition.action is not None else None,
        field="action",
        maximum=64,
        pattern=_EVENT_RE,
    )
    digest = _bounded_text(
        definition.payload_sha256,
        field="payload_sha256",
        maximum=64,
        pattern=_DIGEST_RE,
    )
    installation_id = _optional_positive(
        definition.provider_installation_id, field="provider_installation_id"
    )
    repository_id = _optional_positive(
        definition.provider_repository_id, field="provider_repository_id"
    )
    repository_label = _optional_text(
        definition.repository_full_name,
        field="repository_full_name",
        maximum=255,
    )
    schema_version = _integer(
        definition.normalized_schema_version,
        field="normalized_schema_version",
        minimum=1,
    )
    payload = _normalized_payload(definition.normalized_payload)
    return (
        delivery_guid,
        event,
        action,
        digest,
        installation_id,
        repository_id,
        repository_label,
        definition.command_category,
        schema_version,
        payload,
    )


def _delivery(row: _DeliveryRow) -> WebhookDelivery:
    try:
        category = CommandCategory(row.command_category)
        status = DeliveryStatus(row.status)
    except ValueError as exc:
        raise WebhookDeliveryError(
            "stored webhook delivery has an unknown enum value"
        ) from exc
    payload = row.normalized_payload
    if payload is not None and not isinstance(payload, dict):
        raise WebhookDeliveryError(
            "stored webhook delivery has an invalid normalized payload"
        )
    return WebhookDelivery(
        id=row.id,
        delivery_guid=row.delivery_guid,
        event=row.event,
        action=row.action,
        payload_sha256=row.payload_sha256,
        provider_installation_id=row.provider_installation_id,
        provider_repository_id=row.provider_repository_id,
        repository_full_name=row.repository_full_name,
        command_category=category,
        normalized_schema_version=row.normalized_schema_version,
        normalized_payload=cast(dict[str, JsonValue] | None, payload),
        status=status,
        attempt_count=row.attempt_count,
        max_attempts=row.max_attempts,
        available_at=row.available_at,
        lease_owner=row.lease_owner,
        lease_generation=row.lease_generation,
        lease_expires_at=row.lease_expires_at,
        last_heartbeat_at=row.last_heartbeat_at,
        failure_code=row.failure_code,
        failure_actor=row.failure_actor,
        completed_by=row.completed_by,
        received_at=row.received_at,
        started_at=row.started_at,
        processed_at=row.processed_at,
        review_purpose=row.review_purpose, pr_number=row.pr_number,
        automatic_documentation=row.automatic_documentation,
    )


def _by_guid(
    connection: psycopg.Connection[TupleRow], delivery_guid: str
) -> WebhookDelivery | None:
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_DELIVERY_COLUMNS}
            FROM review_agent.github_webhook_deliveries
            WHERE delivery_guid = %s::uuid
            """,
            (delivery_guid,),
        ).fetchone()
    return _delivery(row) if row is not None else None


def get_delivery(
    connection: psycopg.Connection[TupleRow], delivery_id: int
) -> WebhookDelivery:
    """Return one delivery at any durable lifecycle state."""
    _require_transaction(connection)
    resolved_id = _integer(delivery_id, field="delivery_id", minimum=1)
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_DELIVERY_COLUMNS}
            FROM review_agent.github_webhook_deliveries
            WHERE id = %s
            """,
            (resolved_id,),
        ).fetchone()
    if row is None:
        raise DeliveryNotFound("webhook delivery does not exist")
    return _delivery(row)


def require_live_delivery(
    connection: psycopg.Connection[TupleRow],
    *,
    delivery_id: int,
    lease_owner: str,
    lease_generation: int,
) -> WebhookDelivery:
    """Return one exact unexpired processing lease or fail closed."""
    _require_transaction(connection)
    resolved_id = _integer(delivery_id, field="delivery_id", minimum=1)
    owner = _actor(lease_owner, field="lease_owner")
    generation = _integer(lease_generation, field="lease_generation", minimum=1)
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_DELIVERY_COLUMNS}
            FROM review_agent.github_webhook_deliveries
            WHERE id = %s
              AND status = 'processing'
              AND lease_owner = %s
              AND lease_generation = %s
              AND lease_expires_at > statement_timestamp()
            FOR SHARE
            """,
            (resolved_id, owner, generation),
        ).fetchone()
    if row is None:
        raise DeliveryLeaseLost(get_delivery(connection, resolved_id))
    return _delivery(row)


def register_delivery(
    connection: psycopg.Connection[TupleRow],
    *,
    definition: DeliveryDefinition,
    max_attempts: int,
) -> DeliveryRegistration:
    """Persist one normalized delivery or resolve an immutable redelivery."""
    _require_transaction(connection)
    (
        delivery_guid,
        event,
        action,
        payload_sha256,
        installation_id,
        repository_id,
        repository_label,
        category,
        schema_version,
        payload,
    ) = _definition(definition)
    attempt_limit = _integer(max_attempts, field="max_attempts", minimum=1)
    purpose = ReviewPurpose(str(payload.get("purpose", "code")))
    if event == "check_run":
        # A check payload may list unrelated PRs. Only a unique stored owner
        # can narrow scheduling. The gateway revalidates it before admission.
        pr_number = None
        check_id = payload.get("check_run_id")
        if (
            category is CommandCategory.REVIEW and purpose is ReviewPurpose.DOCUMENTATION
            and repository_id is not None and type(check_id) is int and check_id > 0
        ):
            owners = documentation_reviews.check_run_pull_requests(
                connection, check_run_id=check_id, provider_repository_id=repository_id,
            )
            if len(owners) == 1:
                pr_number = owners[0]
    else:
        pr_number = _optional_positive(cast(int | None, payload.get("pr_number")), field="pr_number")
    automatic = purpose is ReviewPurpose.DOCUMENTATION and event == "pull_request" and category is CommandCategory.REVIEW
    if automatic:
        if repository_id is None or pr_number is None:
            raise WebhookDeliveryError("automatic documentation delivery requires an exact repository and PR")
        lock_documentation_delivery(connection, repository_id, pr_number)
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            INSERT INTO review_agent.github_webhook_deliveries (
                delivery_guid, event_name, action, payload_sha256,
                provider_installation_id, provider_repository_id,
                repository_full_name, command_category,
                normalized_schema_version, normalized_payload, status,
                attempt_count, max_attempts, available_at, lease_generation,
                received_at, review_purpose, pr_number, automatic_documentation
            ) VALUES (
                %s::uuid, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                'received', 0, %s, statement_timestamp(), 0,
                statement_timestamp(), %s, %s, %s
            )
            ON CONFLICT (delivery_guid) DO NOTHING
            RETURNING {_DELIVERY_COLUMNS}
            """,
            (
                delivery_guid,
                event,
                action,
                payload_sha256,
                installation_id,
                repository_id,
                repository_label,
                category.value,
                schema_version,
                Jsonb(payload),
                attempt_limit, purpose.value, pr_number, automatic,
            ),
        ).fetchone()
    if row is not None:
        if automatic:
            delay = timedelta(0) if action in {"closed", "converted_to_draft"} else DOCUMENTATION_DEBOUNCE
            connection.execute("UPDATE review_agent.github_webhook_deliveries SET available_at = received_at + %s WHERE id = %s", (delay, row.id))
            connection.execute("""UPDATE review_agent.github_webhook_deliveries
                SET coalesced_by_delivery_id = %s WHERE provider_repository_id = %s AND pr_number = %s
                  AND automatic_documentation AND id < %s AND status IN ('received', 'processing')""",
                (row.id, repository_id, pr_number, row.id))
            connection.execute("""UPDATE review_agent.github_webhook_deliveries
                SET status = 'ignored', failure_code = 'documentation_coalesced', failure_actor = 'documentation-scheduler',
                    completed_by = 'documentation-scheduler', processed_at = statement_timestamp()
                WHERE provider_repository_id = %s AND pr_number = %s AND automatic_documentation
                    AND id < %s AND status = 'received'""", (repository_id, pr_number, row.id))
            return RegisteredDelivery(get_delivery(connection, row.id))
        return RegisteredDelivery(_delivery(row))

    current = _by_guid(connection, delivery_guid)
    if current is None:
        raise WebhookDeliveryError(
            "webhook delivery could not be resolved after registration"
        )
    if current.event != event or current.payload_sha256 != payload_sha256:
        raise DeliveryConflict(current)
    return DuplicateDelivery(current)


def claim_next_delivery(
    connection: psycopg.Connection[TupleRow],
    *,
    lease_owner: str,
    lease_duration: timedelta,
) -> WebhookDelivery | None:
    """Claim one delivery without overlapping live admissions for a review target."""
    _require_transaction(connection)
    owner = _actor(lease_owner, field="lease_owner")
    if lease_duration <= timedelta(0):
        raise WebhookDeliveryError("lease_duration must be positive")
    # SKIP LOCKED alone lets another worker pass the first row before its
    # processing lease is visible. Serialize only this short claim transaction.
    # A separate READ COMMITTED statement sees the preceding claim's commit.
    claim = connection.execute(
        """
        SELECT pg_advisory_xact_lock(hashtextextended('review-agent:webhook:claim', 0)),
               EXISTS (
                   SELECT 1 FROM review_agent.github_webhook_deliveries
                   WHERE status = 'processing' AND lease_expires_at <= statement_timestamp()
               )
        """
    ).fetchone()
    # Fence expired workers before admitting the next request. A heartbeat
    # may still be committing, so a timestamp alone cannot clear the barrier.
    # SKIP LOCKED leaves those rows busy until a later claim or sweep.
    if claim is not None and claim[1]:
        recover_expired_deliveries(connection, limit=8, actor=owner, return_deliveries=False)
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            -- Compute one barrier per target group once, not one prefix scan
            -- per candidate when the queue contains many requests for one PR.
            WITH unresolved AS MATERIALIZED (
                SELECT DISTINCT ON (provider_repository_id, review_purpose)
                       provider_repository_id, review_purpose, available_at, id
                FROM review_agent.github_webhook_deliveries
                WHERE status = 'received' AND command_category = 'review'
                  AND pr_number IS NULL AND attempt_count < max_attempts
                  AND available_at <= statement_timestamp()
                ORDER BY provider_repository_id, review_purpose, available_at, id
            ), candidate AS MATERIALIZED (
                SELECT ready.id
                FROM review_agent.github_webhook_deliveries AS ready
                WHERE ready.status = 'received'
                  AND ready.available_at <= statement_timestamp()
                  AND ready.attempt_count < ready.max_attempts
                  AND NOT EXISTS (
                      SELECT 1 FROM review_agent.github_webhook_deliveries AS busy
                      WHERE ready.command_category = 'review'
                        AND busy.status = 'processing'
                        AND busy.command_category = 'review'
                        -- Superseded updates cannot admit or cancel work.
                        -- A close must not wait for their leases to expire.
                        AND busy.coalesced_by_delivery_id IS NULL
                        AND busy.provider_repository_id = ready.provider_repository_id
                        AND busy.review_purpose = ready.review_purpose
                        -- Unresolved or older reruns must still exclude all PRs.
                        AND (busy.pr_number = ready.pr_number
                             OR busy.pr_number IS NULL OR ready.pr_number IS NULL)
                  )
                  -- Let older unresolved reruns drain even under a steady
                  -- stream of new requests for different PRs in this repo.
                  AND NOT EXISTS (
                      SELECT 1 FROM unresolved AS earlier
                      WHERE ready.command_category = 'review'
                        AND ready.pr_number IS NOT NULL
                        AND earlier.provider_repository_id = ready.provider_repository_id
                        AND earlier.review_purpose = ready.review_purpose
                        AND (earlier.available_at, earlier.id) < (ready.available_at, ready.id)
                  )
                ORDER BY ready.available_at, ready.id
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE review_agent.github_webhook_deliveries AS delivery
            SET status = 'processing',
                attempt_count = delivery.attempt_count + 1,
                lease_owner = %s,
                lease_generation = delivery.lease_generation + 1,
                lease_expires_at = statement_timestamp() + %s,
                last_heartbeat_at = statement_timestamp(),
                failure_code = NULL,
                failure_actor = NULL,
                started_at = COALESCE(delivery.started_at, statement_timestamp())
            FROM candidate
            WHERE delivery.id = candidate.id
              AND delivery.status = 'received'
            RETURNING {_QUALIFIED_DELIVERY_COLUMNS}
            """,
            (owner, lease_duration),
        ).fetchone()
    return _delivery(row) if row is not None else None


def heartbeat_delivery(
    connection: psycopg.Connection[TupleRow],
    *,
    delivery_id: int,
    lease_owner: str,
    lease_generation: int,
    lease_duration: timedelta,
) -> WebhookDelivery:
    """Extend one exact unexpired processing lease."""
    _require_transaction(connection)
    resolved_id = _integer(delivery_id, field="delivery_id", minimum=1)
    owner = _actor(lease_owner, field="lease_owner")
    generation = _integer(lease_generation, field="lease_generation", minimum=1)
    if lease_duration <= timedelta(0):
        raise WebhookDeliveryError("lease_duration must be positive")
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            UPDATE review_agent.github_webhook_deliveries
            SET lease_expires_at = statement_timestamp() + %s,
                last_heartbeat_at = statement_timestamp()
            WHERE id = %s
              AND status = 'processing'
              AND lease_owner = %s
              AND lease_generation = %s
              AND lease_expires_at > statement_timestamp()
            RETURNING {_DELIVERY_COLUMNS}
            """,
            (lease_duration, resolved_id, owner, generation),
        ).fetchone()
    if row is None:
        raise DeliveryLeaseLost(get_delivery(connection, resolved_id))
    return _delivery(row)


def finish_delivery(
    connection: psycopg.Connection[TupleRow],
    *,
    delivery_id: int,
    lease_owner: str,
    lease_generation: int,
    status: TerminalStatus,
    actor: str,
    failure_code: str | None = None,
) -> WebhookDelivery:
    """Finish one exact lease and erase its normalized processing payload."""
    _require_transaction(connection)
    resolved_id = _integer(delivery_id, field="delivery_id", minimum=1)
    owner = _actor(lease_owner, field="lease_owner")
    generation = _integer(lease_generation, field="lease_generation", minimum=1)
    completed_by = _actor(actor, field="actor")
    if status is TerminalStatus.ACCEPTED:
        if failure_code is not None:
            raise WebhookDeliveryError("accepted delivery cannot have a failure_code")
        code = None
    else:
        if failure_code is None:
            raise WebhookDeliveryError(
                "non-accepted deliveries require a failure_code"
            )
        code = _failure_code(failure_code)

    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            UPDATE review_agent.github_webhook_deliveries
            SET status = %s,
                normalized_payload = CASE WHEN review_purpose = 'documentation' THEN normalized_payload ELSE NULL END,
                lease_owner = NULL,
                lease_expires_at = NULL,
                last_heartbeat_at = NULL,
                failure_code = %s,
                failure_actor = %s,
                completed_by = %s,
                processed_at = statement_timestamp()
            WHERE id = %s
              AND status = 'processing'
              AND lease_owner = %s
              AND lease_generation = %s
              AND lease_expires_at > statement_timestamp()
            RETURNING {_DELIVERY_COLUMNS}
            """,
            (
                status.value,
                code,
                completed_by if code is not None else None,
                completed_by,
                resolved_id,
                owner,
                generation,
            ),
        ).fetchone()
    if row is None:
        raise DeliveryLeaseLost(get_delivery(connection, resolved_id))
    return _delivery(row)


def review_admission_expired(
    connection: psycopg.Connection[TupleRow],
    *,
    delivery_id: int,
    maximum_age: timedelta,
) -> bool:
    """Evaluate a review request's admission deadline using the ledger clock."""
    _require_transaction(connection)
    resolved_id = _integer(delivery_id, field="delivery_id", minimum=1)
    if maximum_age <= timedelta(0):
        raise WebhookDeliveryError("maximum_age must be positive")
    row = connection.execute(
        "SELECT command_category = 'review' "
        "AND received_at + %s <= statement_timestamp() "
        "FROM review_agent.github_webhook_deliveries WHERE id = %s",
        (maximum_age, resolved_id),
    ).fetchone()
    if row is None:
        raise DeliveryNotFound("webhook delivery does not exist")
    return bool(row[0])


def retry_or_fail_delivery(
    connection: psycopg.Connection[TupleRow],
    *,
    delivery_id: int,
    lease_owner: str,
    lease_generation: int,
    actor: str,
    failure_code: str,
    retry_delay: timedelta,
    waiting_for_capacity: bool = False,
    retry_at: datetime | None = None,
    review_expires_at: datetime | None = None,
) -> WebhookDelivery:
    """Retry one exact lease; capacity waiting refunds only this claim attempt."""
    _require_transaction(connection)
    resolved_id = _integer(delivery_id, field="delivery_id", minimum=1)
    owner = _actor(lease_owner, field="lease_owner")
    generation = _integer(lease_generation, field="lease_generation", minimum=1)
    failure_actor = _actor(actor, field="actor")
    code = _failure_code(failure_code)
    if retry_delay < timedelta(0):
        raise WebhookDeliveryError("retry_delay must not be negative")

    if waiting_for_capacity and code != "review_waiting_for_capacity":
        raise WebhookDeliveryError("capacity waiting requires its explicit failure code")
    if waiting_for_capacity:
        current = get_delivery(connection, resolved_id)
        if current.command_category is not CommandCategory.REVIEW:
            raise WebhookDeliveryError("only review deliveries can wait for capacity")

    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        row = cursor.execute(
            f"""
            UPDATE review_agent.github_webhook_deliveries AS delivery
            SET attempt_count = delivery.attempt_count - %(refund)s,
                status = CASE
                    WHEN delivery.attempt_count - %(refund)s < delivery.max_attempts
                    THEN 'received'
                    ELSE 'failed'
                END,
                normalized_payload = CASE
                    WHEN delivery.attempt_count - %(refund)s < delivery.max_attempts
                    THEN delivery.normalized_payload
                    WHEN delivery.review_purpose = 'documentation' THEN delivery.normalized_payload
                    ELSE NULL
                END,
                available_at = CASE
                    WHEN delivery.attempt_count - %(refund)s < delivery.max_attempts
                    THEN LEAST(
                        GREATEST(statement_timestamp() + %(retry_delay)s, %(retry_at)s::timestamptz),
                        %(review_expires_at)s::timestamptz
                    )
                    ELSE delivery.available_at
                END,
                lease_owner = NULL,
                lease_expires_at = NULL,
                last_heartbeat_at = NULL,
                failure_code = %(code)s,
                failure_actor = %(actor)s,
                completed_by = CASE
                    WHEN delivery.attempt_count - %(refund)s < delivery.max_attempts
                    THEN NULL
                    ELSE %(actor)s
                END,
                processed_at = CASE
                    WHEN delivery.attempt_count - %(refund)s < delivery.max_attempts
                    THEN NULL
                    ELSE statement_timestamp()
                END
            WHERE delivery.id = %(delivery_id)s
              AND delivery.status = 'processing'
              AND delivery.lease_owner = %(owner)s
              AND delivery.lease_generation = %(generation)s
              AND delivery.lease_expires_at > statement_timestamp()
            RETURNING {_DELIVERY_COLUMNS}
            """,
            {
                "refund": int(waiting_for_capacity),
                "retry_delay": retry_delay,
                "retry_at": retry_at,
                "review_expires_at": review_expires_at,
                "code": code,
                "actor": failure_actor,
                "delivery_id": resolved_id,
                "owner": owner,
                "generation": generation,
            },
        ).fetchone()
    if row is None:
        raise DeliveryLeaseLost(get_delivery(connection, resolved_id))
    return _delivery(row)


def recover_expired_deliveries(
    connection: psycopg.Connection[TupleRow],
    *,
    limit: int,
    actor: str,
    return_deliveries: bool = True,
) -> tuple[WebhookDelivery, ...]:
    """Recover a bounded batch of expired leases without blocking live work."""
    _require_transaction(connection)
    row_limit = _integer(limit, field="limit", minimum=1)
    recovery_actor = _actor(actor, field="actor")
    returning = f"RETURNING {_QUALIFIED_DELIVERY_COLUMNS}" if return_deliveries else ""
    with connection.cursor(row_factory=class_row(_DeliveryRow)) as cursor:
        cursor.execute(
            f"""
            WITH candidate AS MATERIALIZED (
                SELECT id
                FROM review_agent.github_webhook_deliveries
                WHERE status = 'processing'
                  AND lease_expires_at <= statement_timestamp()
                ORDER BY lease_expires_at, id
                FOR UPDATE SKIP LOCKED
                LIMIT %s
            )
            UPDATE review_agent.github_webhook_deliveries AS delivery
            SET status = CASE
                    WHEN delivery.attempt_count < delivery.max_attempts
                    THEN 'received'
                    ELSE 'failed'
                END,
                normalized_payload = CASE
                    WHEN delivery.attempt_count < delivery.max_attempts
                    THEN delivery.normalized_payload
                    WHEN delivery.review_purpose = 'documentation' THEN delivery.normalized_payload
                    ELSE NULL
                END,
                available_at = CASE
                    WHEN delivery.attempt_count < delivery.max_attempts
                    THEN statement_timestamp()
                    ELSE delivery.available_at
                END,
                lease_owner = NULL,
                lease_expires_at = NULL,
                last_heartbeat_at = NULL,
                failure_code = 'processing_lease_expired',
                failure_actor = %s,
                completed_by = CASE
                    WHEN delivery.attempt_count < delivery.max_attempts
                    THEN NULL
                    ELSE %s
                END,
                processed_at = CASE
                    WHEN delivery.attempt_count < delivery.max_attempts
                    THEN NULL
                    ELSE statement_timestamp()
                END
            FROM candidate
            WHERE delivery.id = candidate.id
              AND delivery.status = 'processing'
              AND delivery.lease_expires_at <= statement_timestamp()
            {returning}
            """,
            (row_limit, recovery_actor, recovery_actor),
        )
        rows = cursor.fetchall() if return_deliveries else []
    return tuple(sorted((_delivery(row) for row in rows), key=lambda item: item.id))


DOCUMENTATION_DEBOUNCE = timedelta(seconds=120)


def lock_documentation_delivery(connection: psycopg.Connection[TupleRow], repository_id: int, pr_number: int) -> None:
    """Serialize settled-event admission with intake without creating repository access."""
    _require_transaction(connection)
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"review-agent:docs-delivery:{repository_id}:{pr_number}",))


def documentation_delivery_is_latest(connection: psycopg.Connection[TupleRow], delivery: WebhookDelivery) -> bool:
    if not delivery.automatic_documentation:
        return True
    assert delivery.provider_repository_id is not None and delivery.pr_number is not None
    lock_documentation_delivery(connection, delivery.provider_repository_id, delivery.pr_number)
    row = connection.execute("SELECT coalesced_by_delivery_id IS NULL FROM review_agent.github_webhook_deliveries WHERE id = %s", (delivery.id,)).fetchone()
    return row is not None and row[0] is True

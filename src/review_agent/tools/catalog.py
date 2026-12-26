"""Model-facing schemas paired with their lease-checked handlers."""

from collections.abc import Callable
from typing import Any

from ..capacity import CapacityLimits
from . import deliver, documentation, findings, parts, related_code, schemas, source


def review_tools(
    limits: CapacityLimits,
) -> tuple[tuple[dict[str, Any], Callable[..., str]], ...]:
    return (
        (schemas.REVIEW_AGENT_DOCS_BEGIN, documentation.docs_begin),
        (schemas.REVIEW_AGENT_DOCS_SCOPE, documentation.docs_scope),
        (schemas.REVIEW_AGENT_DOCS_FILE, documentation.docs_file),
        (schemas.REVIEW_AGENT_DOCS_DELIVER, documentation.docs_deliver),
        (schemas.REVIEW_AGENT_BEGIN, source.review_begin),
        (schemas.pr_diff_schema(limits), source.pr_diff),
        (schemas.REVIEW_AGENT_PR_FILES, source.pr_files),
        (schemas.REVIEW_AGENT_PR_FILE, source.pr_file),
        (schemas.REVIEW_AGENT_JAVA_GUIDANCE, source.review_java_guidance),
        (schemas.REVIEW_AGENT_RELATED_CODE, related_code.related_code),
        (schemas.REVIEW_AGENT_MEMORY_CONTEXT, findings.finding_history),
        (schemas.REVIEW_AGENT_MEMORY_RECORD, findings.record_review_findings),
        (schemas.REVIEW_AGENT_PART_REPORT, parts.review_part_report),
        (schemas.REVIEW_AGENT_DELIVER, deliver.review_deliver),
    )

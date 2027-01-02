"""A provenance token for unit tests with no database. Production issues one only after a
successful PostgreSQL check (`persisted_provenance._issue`)."""

from datetime import UTC, datetime
from typing import Any

from src.packages.shared.models import FailureContext
from src.packages.shared.persisted_provenance import VerifiedProvenance, _issue


def issued_token(context: FailureContext, **overrides: Any) -> VerifiedProvenance:
    values: dict[str, Any] = dict(
        incident_id=context.incident_id,
        pipeline_id=f"pipe_{context.incident_id}",
        delivery_id="delivery-unit",
        owner=context.repository_owner,
        name=context.repository_name,
        head_sha=context.commit_sha,
        head_branch=context.branch,
        run_id=context.run_id,
        run_attempt=1,
        installation_id=42,
        event_repository_id=1001,
        source_repository_id=1001,
        verified_at=datetime.now(UTC),
        semantic_key="unit",
    )
    return _issue(**{**values, **overrides})

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

from src.packages.database.repositories import (
    ApprovalRepository,
    ApprovalRepositoryProtocol,
    MutationRepository,
    MutationRepositoryProtocol,
    PipelineRepository,
    PipelineRepositoryProtocol,
)
from src.packages.database.session import get_session_factory
from src.packages.shared.approval_service import ApprovalService, approval_id_for
from src.packages.shared.config import settings
from src.packages.shared.context_resolver import CodebaseContextResolver
from src.packages.shared.diagnosis_evidence import load_diagnosis_context
from src.packages.shared.diagnostic_service import DiagnosticService
from src.packages.shared.fix_service import FixProposalService
from src.packages.shared.logging import get_logger
from src.packages.shared.models import (
    ApprovalRecord,
    ApprovalStatus,
    DiagnosticResult,
    EvidencePackage,
    FailureContext,
    FixProposal,
    PipelineRecord,
    PipelineStatus,
    ValidationResult,
    ValidationStatus,
)
from src.packages.shared.mutation_service import (
    GitMutationService,
    GitMutationServiceProtocol,
)
from src.packages.shared.persisted_provenance import (
    verify_approval_provenance,
    verify_context_provenance,
)
from src.packages.shared.provenance import require_verified_provenance
from src.packages.shared.validation_service import ValidationService


async def default_approver_authority(approval_id: str, slack_user_id: str) -> bool:
    """Phase 2 (ADR-0012): the approver must still be a mapped approver-or-higher member of the
    workspace that owns this approval's pipeline. Read fresh from PostgreSQL."""
    from src.packages.shared.workspace_service import workspace_approver_authorized

    async with get_session_factory()() as session:
        return await workspace_approver_authorized(session, approval_id, slack_user_id)


logger = get_logger("akesis.remediation_orchestrator")


class OrchestrationError(Exception):
    """Base exception for pipeline orchestration failures."""

    pass


class DiagnosticServiceProtocol(Protocol):
    async def diagnose_failure(
        self,
        context: FailureContext,
        evidence_package: EvidencePackage | None = None,
        provenance: Any = None,
    ) -> DiagnosticResult: ...


class ContextResolverProtocol(Protocol):
    async def resolve_context(
        self, failure_context: FailureContext, repo_root: Any = None, *, provenance: Any = None
    ) -> EvidencePackage: ...


class FixProposalServiceProtocol(Protocol):
    async def generate_fix_proposal(
        self,
        context: FailureContext,
        evidence_package: EvidencePackage,
        diagnostic_result: DiagnosticResult | None = None,
    ) -> FixProposal: ...


class ValidationServiceProtocol(Protocol):
    async def validate_fix(
        self,
        proposal: FixProposal,
        context: FailureContext,
        repo_root: Any = None,
    ) -> ValidationResult: ...


class ApprovalServiceProtocol(Protocol):
    async def request_approval(
        self,
        context: FailureContext,
        proposal: FixProposal,
        validation: ValidationResult,
    ) -> ApprovalRecord: ...


@asynccontextmanager
async def default_orchestrator_repositories() -> AsyncIterator[
    tuple[
        ApprovalRepositoryProtocol,
        MutationRepositoryProtocol,
        PipelineRepositoryProtocol,
    ]
]:
    """Default repository factory yielding approval, mutation, and pipeline repositories."""
    factory = get_session_factory()
    async with factory() as session:
        yield (
            ApprovalRepository(session),
            MutationRepository(session),
            PipelineRepository(session),
        )


class RemediationOrchestratorProtocol(Protocol):
    """Protocol for end-to-end remediation pipeline orchestration."""

    async def process_failure(self, context: FailureContext) -> PipelineRecord:
        """Executes failure ingestion through diagnostic, fix, validation, and approval gate."""
        ...

    async def resume_approval(
        self,
        approval_id: str,
    ) -> PipelineRecord:
        """Resumes pipeline after human decision is recorded, executing mutation if approved."""
        ...


class RemediationOrchestrator:
    """Coordinates end-to-end CI remediation stages with human authorization and durable state."""

    def __init__(
        self,
        repository_factory: (
            Callable[
                [],
                AbstractAsyncContextManager[
                    tuple[
                        ApprovalRepositoryProtocol,
                        MutationRepositoryProtocol,
                        PipelineRepositoryProtocol,
                    ]
                ],
            ]
            | None
        ) = None,
        diagnostic_service: DiagnosticServiceProtocol | None = None,
        context_resolver: ContextResolverProtocol | None = None,
        fix_service: FixProposalServiceProtocol | None = None,
        validation_service: ValidationServiceProtocol | None = None,
        approval_service: ApprovalServiceProtocol | None = None,
        mutation_service: GitMutationServiceProtocol | None = None,
        approver_authority: Callable[[str, str], Awaitable[bool]] | None = None,
    ) -> None:
        self.repository_factory = repository_factory or default_orchestrator_repositories
        self.approver_authority = approver_authority or default_approver_authority
        self.diagnostic_service = diagnostic_service or DiagnosticService()
        self.context_resolver = context_resolver or CodebaseContextResolver()
        self.fix_service = fix_service or FixProposalService()
        self.validation_service = validation_service or ValidationService()
        self.approval_service = approval_service or ApprovalService()
        self.mutation_service = mutation_service or GitMutationService()

    async def process_failure(self, context: FailureContext) -> PipelineRecord:
        """Executes failure ingestion through diagnostic, fix, validation, and approval gate.

        Fails closed before any persistence or external call while the provenance hold is active.
        """
        require_verified_provenance()  # first: no database read before the hold refuses
        # Diagnose only the persisted, final workflow-log evidence (Phase 1.11), never the
        # caller's copy of the signal. Raises LogEvidencePending while logs are still in flight.
        async with get_session_factory()() as session:
            context = await load_diagnosis_context(context, session=session)
        provenance = await verify_context_provenance(context)
        return await self._process_failure_unchecked(context, provenance)

    async def _process_failure_unchecked(
        self, context: FailureContext, provenance: Any = None
    ) -> PipelineRecord:
        """Pipeline body. Private: callers must go through the gated public entry point."""
        pipeline_id = f"pipe_{context.incident_id}"
        now = datetime.now(UTC)

        async with self.repository_factory() as (_, _, pipe_repo):
            # 1. Idempotency check: only an admitted, untouched (`received`) pipeline proceeds
            existing = await pipe_repo.get_by_incident_id(context.incident_id)
            if existing is not None and existing.status != PipelineStatus.RECEIVED:
                logger.info(
                    "pipeline_already_exists_for_incident",
                    incident_id=context.incident_id,
                    status=existing.status.value,
                )
                return existing

            record = existing or PipelineRecord(
                pipeline_id=pipeline_id,
                incident_id=context.incident_id,
                repository_owner=context.repository_owner,
                repository_name=context.repository_name,
                run_id=context.run_id,
                commit_sha=context.commit_sha,
                # Only verified provenance anchors a pipeline to a workspace (ADR-0012).
                installation_id=(
                    context.provenance.installation_id if context.provenance else None
                ),
                status=PipelineStatus.RECEIVED,
                failure_context_json=context.model_dump_json(),
                created_at=now,
                updated_at=now,
            )
            if existing is None:
                await pipe_repo.create_pipeline(record)
            pipeline_id = record.pipeline_id

        logger.info(
            "pipeline_started",
            pipeline_id=pipeline_id,
            incident_id=context.incident_id,
            category=context.signal.category,
        )

        try:
            # 2. Stage: Diagnosis
            async with self.repository_factory() as (_, _, pipe_repo):
                await pipe_repo.update_pipeline_state(pipeline_id, PipelineStatus.DIAGNOSING)

            # One verified snapshot per incident: diagnosis and fix synthesis share this evidence.
            evidence_pkg = await self.context_resolver.resolve_context(
                failure_context=context,
                provenance=provenance,
            )
            diag_result = await self.diagnostic_service.diagnose_failure(
                context=context, evidence_package=evidence_pkg, provenance=provenance
            )
            diag_id = f"diag_{context.incident_id}"

            if not diag_result.proposal.is_fixable:
                err_msg = (
                    f"Diagnosis concluded issue is not fixable: {diag_result.proposal.root_cause}"
                )
                async with self.repository_factory() as (_, _, pipe_repo):
                    updated = await pipe_repo.update_pipeline_state(
                        pipeline_id,
                        PipelineStatus.FAILED,
                        diagnosis_id=diag_id,
                        failure_reason=err_msg,
                    )
                logger.info("pipeline_halted_unfixable", incident_id=context.incident_id)
                return updated or record

            # 3. Stage: Codebase context availability (resolved once, before diagnosis)
            if (
                evidence_pkg.retrieval_status in ("unavailable", "empty")
                or len(evidence_pkg.code_evidences) == 0
            ):
                notes_msg = (
                    "; ".join(evidence_pkg.retrieval_notes) or "No source code evidence available"
                )
                err_msg = (
                    f"Remediation halted: Codebase context unavailable "
                    f"({evidence_pkg.retrieval_status}): {notes_msg}"
                )
                logger.warning(
                    "pipeline_halted_context_unavailable",
                    incident_id=context.incident_id,
                    retrieval_status=evidence_pkg.retrieval_status,
                    notes=evidence_pkg.retrieval_notes,
                )
                async with self.repository_factory() as (_, _, pipe_repo):
                    updated = await pipe_repo.update_pipeline_state(
                        pipeline_id,
                        PipelineStatus.FAILED,
                        diagnosis_id=diag_id,
                        failure_reason=err_msg,
                    )
                return updated or record

            # 4. Stage: Fix Synthesis
            async with self.repository_factory() as (_, _, pipe_repo):
                await pipe_repo.update_pipeline_state(
                    pipeline_id,
                    PipelineStatus.PROPOSING,
                    diagnosis_id=diag_id,
                )

            fix_prop = await self.fix_service.generate_fix_proposal(
                context=context,
                evidence_package=evidence_pkg,
                diagnostic_result=diag_result,
            )

            if not fix_prop.is_valid or fix_prop.status != "proposed":
                reasons = ", ".join(fix_prop.rejection_reasons) or "Proposal invalid"
                err_msg = f"Fix proposal rejected or ineligible: {reasons}"
                async with self.repository_factory() as (_, _, pipe_repo):
                    updated = await pipe_repo.update_pipeline_state(
                        pipeline_id,
                        PipelineStatus.REJECTED,
                        diagnosis_id=diag_id,
                        proposal_id=fix_prop.proposal_id,
                        failure_reason=err_msg,
                        proposal_json=fix_prop.model_dump_json(),
                    )
                logger.warning(
                    "pipeline_halted_invalid_proposal",
                    incident_id=context.incident_id,
                    reasons=fix_prop.rejection_reasons,
                )
                return updated or record

            # 5. Stage: Sandbox Validation
            async with self.repository_factory() as (_, _, pipe_repo):
                await pipe_repo.update_pipeline_state(
                    pipeline_id,
                    PipelineStatus.VALIDATING,
                    proposal_id=fix_prop.proposal_id,
                    proposal_json=fix_prop.model_dump_json(),
                )

            val_result = await self.validation_service.validate_fix(
                proposal=fix_prop,
                context=context,
            )

            if val_result.status != ValidationStatus.PASSED or val_result.exit_code != 0:
                err_msg = (
                    f"Sandbox validation failed: status={val_result.status.value}, "
                    f"exit_code={val_result.exit_code}, error={val_result.stderr.strip()}"
                )
                async with self.repository_factory() as (_, _, pipe_repo):
                    updated = await pipe_repo.update_pipeline_state(
                        pipeline_id,
                        PipelineStatus.FAILED,
                        proposal_id=fix_prop.proposal_id,
                        failure_reason=err_msg,
                        proposal_json=fix_prop.model_dump_json(),
                        validation_json=val_result.model_dump_json(),
                    )
                logger.warning(
                    "pipeline_halted_validation_failed",
                    incident_id=context.incident_id,
                    status=val_result.status.value,
                    exit_code=val_result.exit_code,
                )
                return updated or record

            # 6. Stage: Request Human Authorization (Post to Slack)
            # Persist the complete workflow before the interactive card can be used.
            approval_id = approval_id_for(context.incident_id, fix_prop.commit_sha)
            async with self.repository_factory() as (_, _, pipe_repo):
                await pipe_repo.update_pipeline_state(
                    pipeline_id,
                    PipelineStatus.AWAITING_APPROVAL,
                    diagnosis_id=diag_id,
                    proposal_id=fix_prop.proposal_id,
                    approval_id=approval_id,
                    failure_context_json=context.model_dump_json(),
                    proposal_json=fix_prop.model_dump_json(),
                    validation_json=val_result.model_dump_json(),
                )
            appr_record = await self.approval_service.request_approval(
                context=context,
                proposal=fix_prop,
                validation=val_result,
            )
            if appr_record.approval_id != approval_id:
                # The pipeline row must point at the record that was actually persisted.
                raise OrchestrationError(
                    "Approval record identifier does not match the persisted pipeline"
                )

            async with self.repository_factory() as (_, _, pipe_repo):
                updated = await pipe_repo.get_pipeline(pipeline_id)

            logger.info(
                "pipeline_awaiting_approval",
                pipeline_id=pipeline_id,
                approval_id=appr_record.approval_id,
            )
            return updated or record

        except Exception as err:
            logger.error(
                "pipeline_unexpected_error", error=str(err), incident_id=context.incident_id
            )
            async with self.repository_factory() as (_, _, pipe_repo):
                updated = await pipe_repo.update_pipeline_state(
                    pipeline_id,
                    PipelineStatus.FAILED,
                    failure_reason=f"Pipeline exception: {err}",
                )
            return updated or record

    async def resume_approval(
        self,
        approval_id: str,
    ) -> PipelineRecord:
        """Resumes pipeline after human decision is recorded, executing mutation if approved.

        Strict Security Invariants:
        - NEVER fabricates fallback proposals or validations.
        - Loads and deserializes exact persisted FailureContext, FixProposal, and ValidationResult.
        - Verifies exact proposal ID, commit SHA, and passed validation before mutation.
        - Fails closed before any database read while the provenance hold is active.
        """
        require_verified_provenance()  # first: no database read before the hold refuses
        await verify_approval_provenance(approval_id)
        return await self._resume_approval_unchecked(approval_id)

    async def _resume_approval_unchecked(self, approval_id: str) -> PipelineRecord:
        """Resume body. Private: callers must go through the gated public entry point."""
        async with self.repository_factory() as (appr_repo, mut_repo, pipe_repo):
            # 1. Retrieve authoritative approval state from PostgreSQL
            approval = await appr_repo.get_approval(approval_id)
            if approval is None:
                raise OrchestrationError(f"Approval record '{approval_id}' not found.")

            pipeline = await pipe_repo.get_by_approval_id(approval_id)
            if pipeline is None:
                pipeline = await pipe_repo.get_by_incident_id(approval.incident_id)

            if pipeline is None:
                raise OrchestrationError(f"Pipeline record for approval '{approval_id}' not found.")

            # If already completed or mutating, maintain idempotency
            if pipeline.status in (PipelineStatus.COMPLETED, PipelineStatus.MUTATING):
                logger.info(
                    "pipeline_already_processed_or_mutating",
                    pipeline_id=pipeline.pipeline_id,
                    status=pipeline.status.value,
                )
                return pipeline

            # 2. Check Decision
            if approval.status == ApprovalStatus.REJECTED:
                updated = await pipe_repo.update_pipeline_state(
                    pipeline.pipeline_id,
                    PipelineStatus.REJECTED,
                    failure_reason=f"Rejected by reviewer: {approval.decided_by or 'reviewer'}",
                )
                logger.info("pipeline_remediation_rejected", approval_id=approval_id)
                return updated or pipeline

            if approval.status != ApprovalStatus.APPROVED:
                raise OrchestrationError(
                    f"Approval record status must be 'approved' (got {approval.status.value})."
                )
            # Phase 1.14c: the decision is re-authorized at execution time, not trusted from the
            # job. The recorded approver must still be on the configured approver allowlist.
            if (
                not approval.decided_by
                or approval.decided_by not in settings.slack_approver_user_ids
            ):
                raise OrchestrationError("Approval was not decided by an authorized approver")
            # Phase 2 (ADR-0012): and they must still hold an approver role in the owning
            # workspace, so revoking a member stops their pending approvals.
            if not await self.approver_authority(approval_id, approval.decided_by):
                raise OrchestrationError("Approver is not an authorized approver in the workspace")

            # 3. Retrieve and deserialize authoritative persisted context, proposal, and validation
            if not pipeline.failure_context_json:
                raise OrchestrationError("Durable failure context missing from pipeline record.")
            if not pipeline.proposal_json:
                raise OrchestrationError("Durable fix proposal missing from pipeline record.")
            if not pipeline.validation_json:
                raise OrchestrationError("Durable validation result missing from pipeline record.")

            try:
                context = FailureContext.model_validate_json(pipeline.failure_context_json)
                proposal = FixProposal.model_validate_json(pipeline.proposal_json)
                validation = ValidationResult.model_validate_json(pipeline.validation_json)
            except Exception as err:
                raise OrchestrationError(
                    f"Failed to deserialize durable pipeline objects: {err}"
                ) from err

            # 4. Strict Security Verification of Invariants
            if (
                pipeline.approval_id != approval.approval_id
                or pipeline.incident_id != approval.incident_id
                or context.incident_id != pipeline.incident_id
                or context.repository_owner != pipeline.repository_owner
                or context.repository_name != pipeline.repository_name
                or context.run_id != pipeline.run_id
                or context.commit_sha != pipeline.commit_sha
                # Phase 2 (ADR-0012): the job acts only through the installation that anchors the
                # pipeline to its workspace, as recorded in verified provenance.
                or pipeline.installation_id is None
                or context.provenance is None
                or context.provenance.installation_id != pipeline.installation_id
                or proposal.incident_id != context.incident_id
                or validation.incident_id != context.incident_id
                or validation.commit_sha != context.commit_sha
            ):
                raise OrchestrationError("Persisted pipeline context does not match approval")
            if approval.proposal_id != proposal.proposal_id:
                raise OrchestrationError(
                    f"Approval proposal_id '{approval.proposal_id}' does not match "
                    f"persisted proposal_id '{proposal.proposal_id}'"
                )
            if approval.commit_sha != proposal.commit_sha:
                raise OrchestrationError(
                    f"Approval commit_sha '{approval.commit_sha}' does not match "
                    f"persisted proposal commit_sha '{proposal.commit_sha}'"
                )
            if context.commit_sha != proposal.commit_sha:
                raise OrchestrationError(
                    f"Context commit_sha '{context.commit_sha}' does not match "
                    f"persisted proposal commit_sha '{proposal.commit_sha}'"
                )
            if not proposal.is_valid or proposal.status != "proposed":
                raise OrchestrationError(f"Cannot mutate invalid proposal '{proposal.proposal_id}'")
            if validation.status != ValidationStatus.PASSED or validation.exit_code != 0:
                raise OrchestrationError(
                    f"Cannot mutate unvalidated proposal '{proposal.proposal_id}'"
                )
            if validation.proposal_id != proposal.proposal_id:
                raise OrchestrationError("Validation result does not match proposal ID")

            # 5. Update pipeline state to APPROVED -> MUTATING
            await pipe_repo.update_pipeline_state(
                pipeline.pipeline_id,
                PipelineStatus.MUTATING,
            )

        # 6. Execute controlled Git Mutation & PR creation using exact persisted objects
        try:
            mutation_rec = await self.mutation_service.create_pull_request(
                context=context,
                proposal=proposal,
                validation=validation,
                approval=approval,
            )

            async with self.repository_factory() as (_, _, pipe_repo):
                updated = await pipe_repo.update_pipeline_state(
                    pipeline.pipeline_id,
                    PipelineStatus.COMPLETED,
                    mutation_id=mutation_rec.mutation_id,
                    pr_number=mutation_rec.pr_number,
                    pr_url=mutation_rec.pr_url,
                )
            logger.info(
                "pipeline_completed_successfully",
                pipeline_id=pipeline.pipeline_id,
                pr_number=mutation_rec.pr_number,
            )
            return updated or pipeline

        except Exception as err:
            logger.error(
                "pipeline_mutation_failed", error=str(err), pipeline_id=pipeline.pipeline_id
            )
            async with self.repository_factory() as (_, _, pipe_repo):
                updated = await pipe_repo.update_pipeline_state(
                    pipeline.pipeline_id,
                    PipelineStatus.FAILED,
                    failure_reason=f"Mutation failed: {err}",
                )
            return updated or pipeline

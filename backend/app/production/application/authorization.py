"""Persisted single-action grants; all entry points require trusted user identity."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.models import ProjectCreativeProfile, User
from app.access.projects import ProjectService
from app.assets.models import Asset, Shot
from app.contracts.planned_execution import PlannedExecution
from app.contracts.production_commands import ExecutionBody, ExecutionReceipt
from app.contracts.production_facts import FlowProductionGrant
from app.execution.models import NodeRun
from app.production.application.commands import ProductionCommands, execution_receipt
from app.production.command_models import ProductionCommandAuthorization
from app.production.workbench_execution import WorkbenchExecutionService, workbench_request_hash
from app.shared.errors import ConflictError, NotFoundError, ValidationAppError


class ProductionAuthorizations:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _lock(self, *, actor: User, project_id: UUID) -> ProjectCreativeProfile:
        await ProjectService(self._session).get_project_for_owner(
            project_id=project_id, actor=actor
        )
        await WorkbenchExecutionService(self._session, user_id=actor.id).lock_command_scope(
            project_id=project_id,
        )
        profile = await self._session.scalar(
            select(ProjectCreativeProfile)
            .where(ProjectCreativeProfile.project_id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if profile is None:
            raise ConflictError("Project has no creative profile")
        return profile

    async def approve_user_action(
        self,
        *,
        actor: User,
        project_id: UUID,
        decision_id: UUID,
        body: ExecutionBody,
        expires_at: datetime,
        shot_id: UUID | None = None,
        asset_id: UUID | None = None,
    ) -> UUID:
        """Called only for an explicit product user decision, never a model tool.

        Caller commits this grant before scheduling submission. The exact body
        freezes stage, target version, model choice and plan; each grant allows
        one command only. Repeated submission reuses its persisted key.
        """
        if (shot_id is None) == (asset_id is None):
            raise ValidationAppError(
                "Exactly one command target is required",
                details={"code": "COMMAND_TARGET_REQUIRED"},
            )
        profile = await self._lock(actor=actor, project_id=project_id)
        command_key = f"approved:{decision_id}"
        request_hash = workbench_request_hash(body.model_dump(mode="json"))
        existing = await self._session.scalar(
            select(ProductionCommandAuthorization).where(
                ProductionCommandAuthorization.project_id == project_id,
                ProductionCommandAuthorization.command_key == command_key,
            )
        )
        if existing is not None:
            expiry = existing.expires_at
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=UTC)
            if (
                existing.actor_id != actor.id
                or existing.shot_id != shot_id
                or existing.asset_id != asset_id
                or existing.request_hash != request_hash
                or expiry != expires_at
            ):
                raise ConflictError(
                    "Decision was already used for a different authorization",
                    details={"code": "PRODUCTION_DECISION_REUSED"},
                )
            if not existing.explicit_director_delegation and existing.status != "accepted":
                existing.require_director_authorization()
            # Never renew an expired/revoked decision or reset accepted work.
            return existing.id
        if expires_at.tzinfo is None or expires_at <= datetime.now(UTC):
            raise ConflictError("Authorization must have a future timezone-aware expiry")
        if shot_id is not None:
            shot = await self._session.scalar(
                select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id),
            )
            if shot is None:
                raise NotFoundError("Shot not found")
        else:
            asset = await self._session.scalar(
                select(Asset).where(Asset.id == asset_id, Asset.project_id == project_id),
            )
            if asset is None:
                raise NotFoundError("Asset not found")
        authorization_id = uuid4()
        self._session.add(
            ProductionCommandAuthorization(
                id=authorization_id,
                project_id=project_id,
                actor_id=actor.id,
                shot_id=shot_id,
                asset_id=asset_id,
                command_key=command_key,
                request_hash=request_hash,
                body=body.model_dump(mode="json"),
                explicit_director_delegation=True,
                profile_version=profile.version,
                expires_at=expires_at,
                status="approved",
            )
        )
        await self._session.flush()
        return authorization_id

    async def _get(
        self,
        *,
        actor: User,
        project_id: UUID,
        authorization_id: UUID,
    ) -> ProductionCommandAuthorization:
        grant = await self._session.scalar(
            select(ProductionCommandAuthorization)
            .where(
                ProductionCommandAuthorization.id == authorization_id,
                ProductionCommandAuthorization.project_id == project_id,
                ProductionCommandAuthorization.actor_id == actor.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        if grant is None:
            raise NotFoundError("Authorization not found")
        return grant

    async def flow_grant(
        self, *, actor: User, project_id: UUID, authorization_id: UUID,
    ) -> FlowProductionGrant:
        grant = await self._get(
            actor=actor, project_id=project_id, authorization_id=authorization_id,
        )
        if grant.shot_id is not None:
            grant.require_director_authorization()
        if workbench_request_hash(grant.body) != grant.request_hash:
            raise ConflictError("Authorized command payload changed")
        return FlowProductionGrant(
            id=grant.id, project_id=grant.project_id, actor_id=grant.actor_id,
            shot_id=grant.shot_id, asset_id=grant.asset_id, command_key=grant.command_key,
            request_hash=grant.request_hash, body=dict(grant.body), status=grant.status,
            node_run_id=grant.node_run_id,
        )

    async def approve_asset_user_action(
        self, *, actor: User, project_id: UUID, asset_id: UUID,
        body: dict[str, object], command_key: str,
    ) -> FlowProductionGrant:
        """Record a bounded asset command for the authenticated direct submit transaction."""
        profile = await self._lock(actor=actor, project_id=project_id)
        asset = await self._session.get(Asset, asset_id)
        if asset is None or asset.project_id != project_id:
            raise NotFoundError("Asset not found")
        grant = ProductionCommandAuthorization(
            project_id=project_id, actor_id=actor.id, asset_id=asset_id,
            command_key=command_key, request_hash=workbench_request_hash(body), body=body,
            profile_version=profile.version, expires_at=datetime.now(UTC) + timedelta(minutes=15),
            status="approved", explicit_director_delegation=False,
        )
        self._session.add(grant)
        await self._session.flush()
        return await self.flow_grant(actor=actor, project_id=project_id, authorization_id=grant.id)

    async def record_asset_user_receipt(
        self, *, actor: User, project_id: UUID, authorization_id: UUID, receipt: ExecutionReceipt,
    ) -> FlowProductionGrant:
        grant = await self._get(
            actor=actor, project_id=project_id, authorization_id=authorization_id,
        )
        if grant.asset_id is None or grant.body.get("plan_fingerprint") != receipt.plan_fingerprint:
            raise ConflictError("Asset receipt does not match its authorization")
        if grant.status == "approved":
            grant.status = "accepted"
            grant.node_run_id = receipt.node_run_id
            await self._session.flush()
        elif grant.status != "accepted" or grant.node_run_id != receipt.node_run_id:
            raise ConflictError("Asset receipt does not match its authorization")
        return await self.flow_grant(actor=actor, project_id=project_id, authorization_id=grant.id)

    async def revoke(self, *, actor: User, project_id: UUID, authorization_id: UUID) -> None:
        await self._lock(actor=actor, project_id=project_id)
        grant = await self._get(
            actor=actor, project_id=project_id, authorization_id=authorization_id
        )
        if not grant.command_key.startswith("approved:"):
            raise NotFoundError("Director authorization not found")
        if grant.status == "approved":
            grant.status = "revoked"
            await self._session.flush()
        # Already accepted work remains a production fact; revoke cannot cancel it.

    async def submit(
        self,
        *,
        actor: User,
        project_id: UUID,
        authorization_id: UUID,
        planned_execution: PlannedExecution | None = None,
    ) -> ExecutionReceipt:
        profile = await self._lock(actor=actor, project_id=project_id)
        grant = await self._get(
            actor=actor, project_id=project_id, authorization_id=authorization_id
        )
        grant.require_director_authorization()
        if grant.status == "accepted":
            run = await self._session.get(NodeRun, grant.node_run_id)
            if run is None or run.project_id != project_id:
                raise ConflictError("Accepted command receipt is missing")
            expected = planned_execution.model_dump(mode="json") if planned_execution else None
            if run.input_snapshot.get("planned_execution") != expected:
                raise ConflictError("Accepted command belongs to a different plan")
            return await execution_receipt(self._session, run)
        if profile.version != grant.profile_version:
            raise ConflictError(
                "Authorization is stale",
                details={"code": "PRODUCTION_AUTHORIZATION_INVALID"},
            )
        body = ExecutionBody.model_validate(grant.body)
        if workbench_request_hash(body.model_dump(mode="json")) != grant.request_hash:
            raise ConflictError("Authorized command payload changed")
        if grant.asset_id is not None:
            raise ValidationAppError(
                "Asset command submission is not wired yet",
                details={"code": "ASSET_COMMAND_NOT_WIRED"},
            )
        if grant.shot_id is None:
            raise ConflictError("Authorization has no shot target")
        receipt = await ProductionCommands(self._session).submit_user_execution(
            actor=actor,
            project_id=project_id,
            shot_id=grant.shot_id,
            body=body,
            command_key=grant.command_key,
            planned_execution=planned_execution,
        )
        grant.status = "accepted"
        grant.node_run_id = receipt.node_run_id
        await self._session.flush()
        return receipt

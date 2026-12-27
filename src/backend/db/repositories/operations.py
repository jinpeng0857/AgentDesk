"""Tool operation ledger persistence and lease handling."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.db.models import ToolOperationRecord


class OperationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_idempotency_key(self, idempotency_key: str) -> ToolOperationRecord | None:
        result = await self._session.execute(
            select(ToolOperationRecord).where(
                ToolOperationRecord.idempotency_key == idempotency_key
            )
        )
        return result.scalar_one_or_none()

    async def get_by_operation_id(self, operation_id: str) -> ToolOperationRecord | None:
        result = await self._session.execute(
            select(ToolOperationRecord).where(ToolOperationRecord.operation_id == operation_id)
        )
        return result.scalar_one_or_none()

    async def list_for_ticket(self, ticket_id: uuid.UUID) -> list[ToolOperationRecord]:
        result = await self._session.execute(
            select(ToolOperationRecord)
            .where(ToolOperationRecord.ticket_id == ticket_id)
            .order_by(ToolOperationRecord.created_at, ToolOperationRecord.id)
        )
        return list(result.scalars().all())

    async def create_operation(
        self,
        *,
        ticket_id: uuid.UUID,
        operation_id: str,
        tool_name: str,
        args_hash: str,
        idempotency_key: str,
        status: str = "pending",
        lease_holder: str | None = None,
        lease_duration_seconds: int = 60,
    ) -> ToolOperationRecord | None:
        now = datetime.now(UTC)
        lease_expires = now + timedelta(seconds=lease_duration_seconds) if lease_holder else None
        record = ToolOperationRecord(
            ticket_id=ticket_id,
            operation_id=operation_id,
            tool_name=tool_name,
            args_hash=args_hash,
            idempotency_key=idempotency_key,
            status=status,
            lease_holder=lease_holder,
            lease_expires_at=lease_expires,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(record)
                await self._session.flush()
        except IntegrityError:
            return None
        return record

    async def acquire_lease(
        self,
        idempotency_key: str,
        *,
        lease_holder: str,
        duration_seconds: int = 60,
    ) -> bool:
        now = datetime.now(UTC)
        new_expires = now + timedelta(seconds=duration_seconds)
        stmt = (
            update(ToolOperationRecord)
            .where(
                ToolOperationRecord.idempotency_key == idempotency_key,
                ToolOperationRecord.status.notin_(("succeeded", "reconciled")),
                (ToolOperationRecord.lease_holder.is_(None))
                | (ToolOperationRecord.lease_expires_at < now)
                | (ToolOperationRecord.status.in_(("pending", "failed_retryable"))),
            )
            .values(
                lease_holder=lease_holder,
                lease_expires_at=new_expires,
                status="running",
            )
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        rowcount = int(getattr(result, "rowcount", 0) or 0)
        return rowcount > 0

    async def record_success(
        self,
        idempotency_key: str,
        *,
        encrypted_result: str | None = None,
        result_summary: dict[str, object] | None = None,
    ) -> ToolOperationRecord:
        record = await self.get_by_idempotency_key(idempotency_key)
        if record is None:
            raise LookupError(f"operation with key {idempotency_key} not found")
        record.status = "succeeded"
        record.encrypted_result = encrypted_result
        record.result_summary = result_summary
        record.lease_holder = None
        record.lease_expires_at = None
        await self._session.flush()
        return record

    async def record_failure(
        self,
        idempotency_key: str,
        *,
        status: str,
        result_summary: dict[str, object] | None = None,
    ) -> ToolOperationRecord:
        record = await self.get_by_idempotency_key(idempotency_key)
        if record is None:
            raise LookupError(f"operation with key {idempotency_key} not found")
        record.status = status
        record.result_summary = result_summary
        record.lease_holder = None
        record.lease_expires_at = None
        await self._session.flush()
        return record

    async def mark_reconciled(
        self,
        operation_id: str,
        *,
        handler_id: str,
        resolution_summary: str,
    ) -> ToolOperationRecord | None:
        """Transition a ``needs_reconciliation`` operation to ``reconciled``."""
        record = await self.get_by_operation_id(operation_id)
        if record is None:
            return None
        is_legacy_unverified = (
            isinstance(record.result_summary, dict)
            and record.result_summary.get("reconciliation_required") is True
        )
        if record.status != "needs_reconciliation" and not is_legacy_unverified:
            return None
        merged_summary: dict[str, object] = dict(record.result_summary or {})
        merged_summary["reconciliation_required"] = False
        merged_summary["reconciled_by"] = handler_id
        merged_summary["reconciled_at"] = datetime.now(UTC).isoformat()
        merged_summary["reconciliation_note"] = resolution_summary[:500]
        record.status = "reconciled"
        record.result_summary = merged_summary
        record.lease_holder = None
        record.lease_expires_at = None
        await self._session.flush()
        return record


class SessionOperationRepository:
    """Commit-per-call OperationRepository backed by an independent session_factory.

    Isolates ledger transitions (running lease, succeeded, failed_final,
    needs_reconciliation) from business-write transaction rollbacks or timeouts.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get_by_idempotency_key(self, idempotency_key: str) -> ToolOperationRecord | None:
        async with self._session_factory() as session:
            return await OperationRepository(session).get_by_idempotency_key(idempotency_key)

    async def get_by_operation_id(self, operation_id: str) -> ToolOperationRecord | None:
        async with self._session_factory() as session:
            return await OperationRepository(session).get_by_operation_id(operation_id)

    async def list_for_ticket(self, ticket_id: uuid.UUID) -> list[ToolOperationRecord]:
        async with self._session_factory() as session:
            return await OperationRepository(session).list_for_ticket(ticket_id)

    async def create_operation(
        self,
        *,
        ticket_id: uuid.UUID,
        operation_id: str,
        tool_name: str,
        args_hash: str,
        idempotency_key: str,
        status: str = "pending",
        lease_holder: str | None = None,
        lease_duration_seconds: int = 60,
    ) -> ToolOperationRecord | None:
        async with self._session_factory() as session:
            record = await OperationRepository(session).create_operation(
                ticket_id=ticket_id,
                operation_id=operation_id,
                tool_name=tool_name,
                args_hash=args_hash,
                idempotency_key=idempotency_key,
                status=status,
                lease_holder=lease_holder,
                lease_duration_seconds=lease_duration_seconds,
            )
            await session.commit()
            return record

    async def acquire_lease(
        self,
        idempotency_key: str,
        *,
        lease_holder: str,
        duration_seconds: int = 60,
    ) -> bool:
        async with self._session_factory() as session:
            acquired = await OperationRepository(session).acquire_lease(
                idempotency_key,
                lease_holder=lease_holder,
                duration_seconds=duration_seconds,
            )
            await session.commit()
            return acquired

    async def record_success(
        self,
        idempotency_key: str,
        *,
        encrypted_result: str | None = None,
        result_summary: dict[str, object] | None = None,
    ) -> ToolOperationRecord:
        async with self._session_factory() as session:
            record = await OperationRepository(session).record_success(
                idempotency_key,
                encrypted_result=encrypted_result,
                result_summary=result_summary,
            )
            await session.commit()
            return record

    async def record_failure(
        self,
        idempotency_key: str,
        *,
        status: str,
        result_summary: dict[str, object] | None = None,
    ) -> ToolOperationRecord:
        async with self._session_factory() as session:
            record = await OperationRepository(session).record_failure(
                idempotency_key,
                status=status,
                result_summary=result_summary,
            )
            await session.commit()
            return record

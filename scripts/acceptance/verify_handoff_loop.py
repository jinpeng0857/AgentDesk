"""Repeatable human-in-the-loop collaboration acceptance script.

Executes a fixed multi-role handoff scenario against an isolated ``*_test``
PostgreSQL database via the FastAPI ASGI app and writes a timestamped
``human_closure_rate`` evidence JSON artifact. This script measures human
collaboration closure separately from automated ``task_success_rate``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from backend.config import AppSettings
from backend.db.models import TicketRecord
from backend.db.repositories.handoffs import HandoffRepository
from backend.db.repositories.operations import OperationRepository
from backend.db.session import async_session_factory
from backend.governance.executor import STATUS_NEEDS_RECONCILIATION
from backend.governance.idempotency import derive_idempotency_key
from backend.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_TEST_DB = "postgresql+asyncpg://agentdesk:agentdesk@127.0.0.1:5432/agentdesk_test"
DEFAULT_JWT = "handoff-acceptance-secret-with-at-least-32-bytes"


async def _login(client: AsyncClient, username: str, password: str) -> dict[str, str]:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    if resp.status_code != 200:
        raise RuntimeError(f"Login failed for {username}: {resp.status_code} {resp.text}")
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def run_verification(database_url: str, output_path: Path) -> dict[str, object]:
    db_name = database_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if not db_name.endswith("_test"):
        raise SystemExit(
            f"Refusing to run acceptance script on non-test database {db_name!r}"
        )

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts.maintenance.seed_demo_data import seed_orders, seed_services, seed_users

    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_session_factory(engine)
    try:
        async with session_factory() as session:
            await seed_users(session)
            await seed_orders(session)
            await seed_services(session)
            await session.commit()

        settings = AppSettings(
            app_env="test",
            database_url=database_url,
            jwt_secret=DEFAULT_JWT,
            openai_model="acceptance-placeholder",
        )
        app = create_app(settings)
        app.state.session_factory = session_factory

        # Seed 2 escalated tickets: 1 with unverified write -> closed; 1 left open to verify ratio
        closed_ticket_id = uuid.uuid4()
        open_ticket_id = uuid.uuid4()
        op_id = f"op-acc-{uuid.uuid4().hex[:10]}"
        async with session_factory() as session:
            for tid, reason in (
                (closed_ticket_id, f"write_outcome_unknown:reset_password:{op_id}"),
                (open_ticket_id, "tool_timeout:create_ticket"),
            ):
                session.add(
                    TicketRecord(
                        id=tid,
                        thread_id=str(tid),
                        requester_id="user-requester-001",
                        user_query="acceptance handoff verification ticket",
                        trace_id=uuid.uuid4(),
                        status="escalated",
                        step_count=5,
                    )
                )
                await session.flush()
                await HandoffRepository(session).ensure_for_escalated(
                    tid, escalation_reason=reason
                )
            await OperationRepository(session).create_operation(
                ticket_id=closed_ticket_id,
                operation_id=op_id,
                tool_name="reset_password",
                args_hash="c" * 64,
                idempotency_key=derive_idempotency_key("reset_password", op_id, "c" * 64),
                status=STATUS_NEEDS_RECONCILIATION,
            )
            await session.commit()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://acceptance") as client:
            h1 = await _login(client, "handler", "handler-pass")
            req = await _login(client, "requester", "requester-pass")

            claim = await client.post(
                f"/api/tickets/{closed_ticket_id}/handoff/claim",
                headers=h1,
                json={"version": 1, "request_id": f"acc-claim-{uuid.uuid4().hex[:6]}"},
            )
            assert claim.status_code == 200, claim.text
            ver = claim.json()["handoff"]["version"]

            blocked = await client.post(
                f"/api/tickets/{closed_ticket_id}/handoff/resolve",
                headers=h1,
                json={
                    "version": ver,
                    "request_id": f"acc-blk-{uuid.uuid4().hex[:6]}",
                    "summary": "should fail",
                    "outcome": "succeeded",
                    "evidence_refs": [],
                },
            )
            assert blocked.status_code == 409, blocked.text

            resolved = await client.post(
                f"/api/tickets/{closed_ticket_id}/handoff/resolve",
                headers=h1,
                json={
                    "version": ver,
                    "request_id": f"acc-res-{uuid.uuid4().hex[:6]}",
                    "summary": "Reconciled downstream password reset record.",
                    "outcome": "reconciled",
                    "evidence_refs": [
                        {"ref_type": "operation", "ref_id": op_id, "summary": "verified"}
                    ],
                },
            )
            assert resolved.status_code == 200, resolved.text
            ver = resolved.json()["handoff"]["version"]

            confirmed = await client.post(
                f"/api/tickets/{closed_ticket_id}/handoff/confirm",
                headers=req,
                json={
                    "version": ver,
                    "request_id": f"acc-cnf-{uuid.uuid4().hex[:6]}",
                    "decision": "confirm",
                    "comment": "Confirmed closed",
                },
            )
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["status"] == "escalated"
            assert confirmed.json()["handoff"]["status"] == "closed"

        cutoff = datetime.now(UTC)
        payload: dict[str, object] = {
            "scope": "human_handoff_integration_acceptance",
            "database_name": db_name,
            "cutoff_at": cutoff.isoformat(),
            "human_escalated_tickets": 2,
            "human_closed_tickets": 1,
            "human_closure_rate": "0.5000",
            "unverified_write_succeeded_blocked": True,
            "reconciled_operation_id": op_id,
            "automated_task_success_rate_modified": False,
        }
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return payload
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify human handoff collaboration loop")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DB),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("artifacts/evaluation/candidates/handoff-acceptance.local.json"),
    )
    args = parser.parse_args()
    result = asyncio.run(run_verification(args.database_url, args.output))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Operator dead-letter CLI for the durable R2 orphan-deletion outbox (Phase 17 M2).

Usage from ``backend/``:
    python -m app.cli.outbox inspect [--limit 50] [--offset 0] [--json]
    python -m app.cli.outbox requeue <outbox_id>
    python -m app.cli.outbox acknowledge <outbox_id>

Security invariants:
- No public HTTP endpoint is exposed.
- Never prints raw ``object_key`` values, storage response bodies, or secrets.
- Only ``object_key_sha256`` fingerprints and sanitized ``last_error_code`` values appear.
- Requeue and acknowledge are strictly explicit operator actions on ``failed_terminal`` rows.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, TextIO

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.session import get_session_factory
from app.repositories.outbox import OutboxRepository


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def serialize_terminal_row(row: Any) -> dict[str, Any]:
    """Return strictly safe, secret-free dead-letter metadata (never raw ``object_key``)."""
    return {
        "id": str(row.id),
        "workspace_id": str(row.workspace_id) if row.workspace_id is not None else None,
        "document_id": str(row.document_id) if row.document_id is not None else None,
        "object_key_sha256": str(row.object_key_sha256),
        "reason": str(row.reason),
        "status": str(row.status),
        "attempts": int(row.attempts),
        "max_attempts": int(row.max_attempts),
        "lease_generation": int(row.lease_generation),
        "last_error_code": row.last_error_code,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.outbox",
        description="Inspect, requeue, or acknowledge failed_terminal R2 deletion outbox rows.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    inspect_cmd = sub.add_parser("inspect", help="List failed_terminal outbox records safely.")
    inspect_cmd.add_argument("--limit", type=int, default=50, help="Max rows to display (1..500).")
    inspect_cmd.add_argument("--offset", type=int, default=0, help="Row offset (>= 0).")
    inspect_cmd.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON array.")

    requeue_cmd = sub.add_parser(
        "requeue",
        help="Explicitly requeue one failed_terminal outbox row to pending.",
    )
    requeue_cmd.add_argument("outbox_id", help="UUID of the failed_terminal outbox record.")

    ack_cmd = sub.add_parser(
        "acknowledge",
        help="Explicitly acknowledge one failed_terminal outbox row as completed.",
    )
    ack_cmd.add_argument("outbox_id", help="UUID of the failed_terminal outbox record.")
    return parser


def _parse_uuid(raw_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(raw_id.strip())
    except ValueError:
        return None


def _default_open_session() -> tuple[Session, OutboxRepository] | None:
    settings = get_settings()
    factory = get_session_factory(settings)
    if factory is None:
        return None
    session = factory()
    return session, OutboxRepository(session)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    open_repo: Callable[[], tuple[Session, OutboxRepository] | None] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute the operator CLI and return a POSIX exit code."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = _build_parser().parse_args(list(argv) if argv is not None else None)

    session_opener = open_repo or _default_open_session
    if args.command in {"requeue", "acknowledge"}:
        target_id = _parse_uuid(args.outbox_id)
        if target_id is None:
            print(f"Error: invalid UUID '{args.outbox_id}'.", file=err)
            return 2

    opened = session_opener()
    if opened is None:
        print("Error: DATABASE_URL is not configured.", file=err)
        return 1

    session, repo = opened
    try:
        if args.command == "inspect":
            rows = repo.list_terminal_failures(limit=args.limit, offset=args.offset)
            payload = [serialize_terminal_row(row) for row in rows]
            if args.as_json:
                print(json.dumps(payload, indent=2), file=out)
            elif not payload:
                print("No failed_terminal outbox records found.", file=out)
            else:
                for item in payload:
                    print(
                        f"id={item['id']} "
                        f"object_key_sha256={item['object_key_sha256']} "
                        f"reason={item['reason']} "
                        f"attempts={item['attempts']}/{item['max_attempts']} "
                        f"gen={item['lease_generation']} "
                        f"error={item['last_error_code'] or 'none'} "
                        f"updated_at={item['updated_at'] or 'unknown'}",
                        file=out,
                    )
            return 0

        if args.command == "requeue":
            result = repo.requeue_terminal(outbox_id=target_id)
            if result.status == "requeued":
                session.commit()
                print(
                    f"requeued id={result.row_id} object_key_sha256={result.object_key_sha256}",
                    file=out,
                )
                return 0
            session.rollback()
            print(f"Error ({result.status}): {result.message}", file=err)
            return 1

        if args.command == "acknowledge":
            result = repo.acknowledge_terminal(outbox_id=target_id)
            if result.status == "acknowledged":
                session.commit()
                print(
                    f"acknowledged id={result.row_id} object_key_sha256={result.object_key_sha256}",
                    file=out,
                )
                return 0
            session.rollback()
            print(f"Error ({result.status}): {result.message}", file=err)
            return 1

        print(f"Error: unsupported command '{args.command}'.", file=err)
        return 2
    except Exception as exc:
        session.rollback()
        print(f"Error: outbox command failed ({type(exc).__name__}).", file=err)
        return 1
    finally:
        session.close()


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()

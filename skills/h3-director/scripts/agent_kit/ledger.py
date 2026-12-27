"""Transactional SQLite ledger for Director CLI budget, depth, and idempotent payment intents."""
from __future__ import annotations

import hashlib
import math
import sqlite3
import time
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

LEDGER_COMMITTED_STATES = (
    "prepared",
    "submitting",
    "acknowledged",
    "uncertain",
    "succeeded",
    "unknown_submit",
    "download_failed",
    "superseded",
)
LEDGER_ACTIVE_STATES = ("prepared", "submitting", "acknowledged", "uncertain", "unknown_submit", "download_failed")

_LEDGER_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    last_blueprint_path TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS shot_meta (
    project_id TEXT NOT NULL,
    shot_id TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_id, shot_id)
);

CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    shot_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    request_digest TEXT NOT NULL,
    tier TEXT NOT NULL,
    model TEXT NOT NULL,
    resolution TEXT NOT NULL,
    duration INTEGER NOT NULL,
    reserved_micro_usd INTEGER NOT NULL,
    estimated_cost_usd REAL NOT NULL,
    run_id TEXT,
    state TEXT NOT NULL,
    depth_counted INTEGER NOT NULL DEFAULT 1,
    error_message TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ops_proj_shot ON operations(project_id, shot_id, created_at DESC);

CREATE TABLE IF NOT EXISTS image_operations (
    operation_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    target_slot TEXT,
    operation TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    requested_n INTEGER NOT NULL DEFAULT 1,
    reserved_micro_usd INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    estimate_status TEXT NOT NULL DEFAULT 'measured',
    is_unverified INTEGER NOT NULL DEFAULT 0,
    job_id TEXT,
    state TEXT NOT NULL,
    error_message TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_img_ops_proj ON image_operations(project_id, created_at DESC);
"""


def compute_namespace(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def ledger_db_path(work_dir: Path, base_url: str, api_key: str) -> Path:
    server_ns = compute_namespace(base_url.rstrip("/").lower())
    tenant_ns = compute_namespace(api_key or "anonymous")
    return work_dir / server_ns / tenant_ns / "ledger.sqlite3"


def usd_to_micro(val: float | int | str | Decimal) -> int:
    if isinstance(val, bool):
        raise ValueError("Budget/cost cannot be a boolean.")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError("Budget/cost must be finite.")
    try:
        dec = Decimal(str(val))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid USD amount: {val!r}") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"USD amount must be finite and non-negative: {val!r}")
    return int((dec * Decimal("1000000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def micro_to_usd(micro: int) -> float:
    return round(micro / 1_000_000.0, 4)


def _tier_bucket(tier: str) -> str:
    return "draft" if str(tier or "").strip().lower() == "draft" else "upgrade"


class LedgerError(RuntimeError):
    """Raised when a budget, depth, or inflight-intent guard blocks an action."""


class StudioLedger:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path, timeout=15.0) as conn:
            conn.executescript(_LEDGER_SCHEMA)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
        return conn

    def record_project(self, project_id: str, title: str, blueprint_path: str | None = None) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO projects (project_id, title, last_blueprint_path, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    title = excluded.title,
                    last_blueprint_path = COALESCE(excluded.last_blueprint_path, projects.last_blueprint_path),
                    updated_at = excluded.updated_at
                """,
                (project_id, title, blueprint_path, now),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def reserve_generation(
        self,
        *,
        project_id: str,
        shot_id: str,
        tier: str,
        model: str,
        resolution: str,
        duration: int,
        estimated_cost_usd: float,
        max_depth: int,
        budget_usd: float,
        request_digest: str,
        expected_unknown_run_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Enforce active intent, depth and budget limits before submitting.
        A confirmed unknown run may be replaced while retaining its cost and depth.
        """
        reserve_micro = usd_to_micro(estimated_cost_usd)
        if reserve_micro <= 0:
            raise LedgerError("Refusing to submit with zero or unknown estimated cost.")
        budget_micro = usd_to_micro(budget_usd)

        op_id = f"op_{uuid.uuid4().hex[:12]}"
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            placeholders = ",".join("?" for _ in LEDGER_ACTIVE_STATES)
            existing_active = conn.execute(
                f"""
                SELECT operation_id, state, idempotency_key, run_id
                FROM operations
                WHERE project_id = ? AND shot_id = ? AND state IN ({placeholders})
                  AND (? IS NULL OR state != 'unknown_submit' OR run_id IS NOT ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (project_id, shot_id, *LEDGER_ACTIVE_STATES, expected_unknown_run_id, expected_unknown_run_id),
            ).fetchone()
            if existing_active:
                conn.execute("ROLLBACK")
                raise LedgerError(
                    f"Active or uncertain local intent already exists for shot {shot_id} "
                    f"(op={existing_active['operation_id']}, state={existing_active['state']}, "
                    f"key={existing_active['idempotency_key']}). Run `status` to reconcile before retrying."
                )

            bucket = _tier_bucket(tier)
            if bucket == "draft":
                tier_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM operations
                    WHERE project_id = ? AND shot_id = ?
                      AND depth_counted = 1 AND state != 'cancelled' AND LOWER(tier) = 'draft'
                    """,
                    (project_id, shot_id),
                ).fetchone()
            else:
                tier_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM operations
                    WHERE project_id = ? AND shot_id = ?
                      AND depth_counted = 1 AND state != 'cancelled' AND LOWER(tier) != 'draft'
                    """,
                    (project_id, shot_id),
                ).fetchone()
            cur_tier_depth = int(tier_row["cnt"] or 0)
            if cur_tier_depth >= max_depth:
                conn.execute("ROLLBACK")
                raise LedgerError(
                    f"Shot {shot_id} reached max {bucket} retry depth ({cur_tier_depth}/{max_depth}). "
                    "Use `trim`, `skip`, or dimensional reduction instead of burning more budget."
                )

            sm = conn.execute(
                "SELECT depth FROM shot_meta WHERE project_id = ? AND shot_id = ?",
                (project_id, shot_id),
            ).fetchone()
            cur_total_depth = int(sm["depth"]) if sm else 0

            c_placeholders = ",".join("?" for _ in LEDGER_COMMITTED_STATES)
            row = conn.execute(
                f"""
                SELECT COALESCE(SUM(reserved_micro_usd), 0) AS total_micro
                FROM operations
                WHERE project_id = ? AND state IN ({c_placeholders})
                """,
                (project_id, *LEDGER_COMMITTED_STATES),
            ).fetchone()
            spent_micro = int(row["total_micro"] or 0)
            if spent_micro + reserve_micro > budget_micro:
                conn.execute("ROLLBACK")
                raise LedgerError(
                    f"Local CLI budget exceeded: spent ${micro_to_usd(spent_micro):.4f} + "
                    f"est ${micro_to_usd(reserve_micro):.4f} > limit ${micro_to_usd(budget_micro):.4f}."
                )

            new_tier_depth = cur_tier_depth + 1
            new_total_depth = cur_total_depth + 1
            idem_key = f"cli-{shot_id}-{bucket[0]}{new_tier_depth}-{uuid.uuid4().hex[:8]}"
            conn.execute(
                """
                INSERT INTO shot_meta (project_id, shot_id, depth, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id, shot_id) DO UPDATE SET
                    depth = excluded.depth,
                    updated_at = excluded.updated_at
                """,
                (project_id, shot_id, new_total_depth, now),
            )
            conn.execute(
                """
                INSERT INTO operations (
                    operation_id, project_id, shot_id, idempotency_key, request_digest,
                    tier, model, resolution, duration, reserved_micro_usd, estimated_cost_usd,
                    run_id, state, depth_counted, error_message, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'prepared', 1, NULL, ?, ?)
                """,
                (
                    op_id,
                    project_id,
                    shot_id,
                    idem_key,
                    request_digest,
                    tier,
                    model,
                    resolution,
                    duration,
                    reserve_micro,
                    micro_to_usd(reserve_micro),
                    now,
                    now,
                ),
            )
            conn.execute("COMMIT")
            return {
                "operation_id": op_id,
                "idempotency_key": idem_key,
                "depth": new_tier_depth,
                "tier_bucket": bucket,
                "total_depth": new_total_depth,
                "reserved_micro_usd": reserve_micro,
                "estimated_cost_usd": micro_to_usd(reserve_micro),
                "state": "prepared",
            }
        except LedgerError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def mark_submitting(self, operation_id: str) -> None:
        self._update_state(operation_id, "submitting")

    def mark_acknowledged(
        self,
        operation_id: str,
        run_id: str,
        *,
        deduplicated: bool = False,
        error_message: str | None = None,
    ) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if deduplicated:
                dup = conn.execute(
                    "SELECT operation_id FROM operations WHERE run_id = ? AND operation_id != ? LIMIT 1",
                    (run_id, operation_id),
                ).fetchone()
                if dup:
                    # Server deduplicated onto an existing run we already counted; avoid double billing & depth locally.
                    cur_op = conn.execute(
                        "SELECT project_id, shot_id, depth_counted FROM operations WHERE operation_id = ?",
                        (operation_id,),
                    ).fetchone()
                    conn.execute(
                        """
                        UPDATE operations
                        SET run_id = ?, state = 'cancelled', reserved_micro_usd = 0,
                            depth_counted = 0, error_message = ?, updated_at = ?
                        WHERE operation_id = ?
                        """,
                        (run_id, "deduplicated onto existing run", now, operation_id),
                    )
                    if cur_op and int(cur_op["depth_counted"] or 0) == 1:
                        conn.execute(
                            """
                            UPDATE shot_meta
                            SET depth = MAX(0, depth - 1), updated_at = ?
                            WHERE project_id = ? AND shot_id = ?
                            """,
                            (now, cur_op["project_id"], cur_op["shot_id"]),
                        )
                    conn.execute("COMMIT")
                    return
            conn.execute(
                """
                UPDATE operations
                SET run_id = ?, state = 'acknowledged', error_message = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (run_id, error_message, now, operation_id),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def mark_uncertain(self, operation_id: str, error_message: str) -> None:
        self._update_state(operation_id, "uncertain", error_message=error_message[:400])

    def unlock_uncertain_ops(
        self, project_id: str, shot_id: str, *, reason: str = "manual_unlock"
    ) -> int:
        """
        Explicitly cancel stuck 'uncertain' / 'unknown_submit' local intents for a shot
        after operator verification, preserving an audit note in error_message.
        """
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE operations
                SET state = 'cancelled',
                    error_message = CASE
                        WHEN error_message IS NULL OR error_message = '' THEN '[' || ? || ']'
                        ELSE error_message || ' [' || ? || ']'
                    END,
                    updated_at = ?
                WHERE project_id = ? AND shot_id = ? AND state IN ('uncertain', 'unknown_submit')
                """,
                (reason, reason, now, project_id, shot_id),
            )
            count = int(cur.rowcount or 0)
            conn.execute("COMMIT")
            return count
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def update_operation_status(
        self,
        operation_id: str,
        state: str,
        *,
        run_id: str | None = None,
        error_message: str | None = None,
    ) -> None:
        self._update_state(operation_id, state, run_id=run_id, error_message=error_message)

    def _update_state(
        self,
        operation_id: str,
        state: str,
        *,
        run_id: str | None = None,
        error_message: str | None = None,
    ) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if run_id is not None:
                conn.execute(
                    """
                    UPDATE operations
                    SET state = ?, run_id = ?, error_message = ?, updated_at = ?
                    WHERE operation_id = ?
                    """,
                    (state, run_id, error_message, now, operation_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE operations
                    SET state = ?, error_message = ?, updated_at = ?
                    WHERE operation_id = ?
                    """,
                    (state, error_message, now, operation_id),
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def get_active_or_uncertain_ops(
        self, project_id: str, shot_id: str | None = None
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            placeholders = ",".join("?" for _ in LEDGER_ACTIVE_STATES)
            if shot_id:
                rows = conn.execute(
                    f"""
                    SELECT * FROM operations
                    WHERE project_id = ? AND shot_id = ? AND state IN ({placeholders})
                    ORDER BY created_at DESC
                    """,
                    (project_id, shot_id, *LEDGER_ACTIVE_STATES),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT * FROM operations
                    WHERE project_id = ? AND state IN ({placeholders})
                    ORDER BY created_at DESC
                    """,
                    (project_id, *LEDGER_ACTIVE_STATES),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def record_image_operation(
        self,
        *,
        project_id: str,
        target_type: str,
        target_id: str,
        operation: str,
        idempotency_key: str,
        requested_n: int = 1,
        pricing: dict[str, Any] | None = None,
        target_slot: str | None = None,
        job_id: str | None = None,
        state: str = "queued",
        error_message: str | None = None,
        budget_usd: float | None = None,
        reuse_unbound_submission: bool = False,
        expected_unbound_key: str | None = None,
    ) -> dict[str, Any]:
        """Record an image/vision operation estimate in image_operations (with optional unified video+image budget cap)."""
        p = pricing or {}
        est_status = str(p.get("estimate_status") or "unverified")
        raw_cost = p.get("estimated_cost_usd")
        if raw_cost is not None:
            est_cost = float(raw_cost)
            is_unverified = 1 if est_status == "unverified" else 0
        else:
            min_cost = p.get("estimated_cost_min_usd")
            est_cost = float(min_cost) if min_cost is not None else 0.0
            is_unverified = 1
            est_status = "unverified"
        reserve_micro = usd_to_micro(max(0.0, est_cost))
        budget_micro = usd_to_micro(budget_usd) if budget_usd is not None else None
        op_id = f"imgop_{uuid.uuid4().hex[:12]}"
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if reuse_unbound_submission:
                pending = conn.execute(
                    """
                    SELECT * FROM image_operations
                    WHERE project_id = ? AND target_type = ? AND target_id = ? AND target_slot IS ?
                      AND operation = ?
                      AND state IN ('submitting', 'unknown_submit') AND COALESCE(job_id, '') = ''
                    ORDER BY created_at, idempotency_key LIMIT 1
                    """,
                    (project_id, target_type, target_id, target_slot, "generate" if operation == "generate_sync" else operation),
                ).fetchone()
                if expected_unbound_key is not None and (
                    pending is None or pending["idempotency_key"] != expected_unbound_key
                ):
                    raise LedgerError("The supplied key does not match an unconfirmed submission for this operation and target.")
                if pending is not None:
                    conn.execute("COMMIT")
                    return dict(pending)
            if budget_micro is not None:
                c_placeholders = ",".join("?" for _ in LEDGER_COMMITTED_STATES)
                vid_row = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(reserved_micro_usd), 0) AS total_micro
                    FROM operations
                    WHERE project_id = ? AND state IN ({c_placeholders})
                    """,
                    (project_id, *LEDGER_COMMITTED_STATES),
                ).fetchone()
                img_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(reserved_micro_usd), 0) AS img_micro
                    FROM image_operations
                    WHERE project_id = ? AND state NOT IN ('failed', 'cancelled') AND idempotency_key != ?
                    """,
                    (project_id, idempotency_key),
                ).fetchone()
                spent_micro = int((vid_row["total_micro"] if vid_row else 0) or 0) + int(
                    (img_row["img_micro"] if img_row else 0) or 0
                )
                if spent_micro + reserve_micro > budget_micro:
                    conn.execute("ROLLBACK")
                    raise LedgerError(
                        f"Local CLI total budget exceeded (video+image): spent ${micro_to_usd(spent_micro):.4f} + "
                        f"est ${micro_to_usd(reserve_micro):.4f} > limit ${micro_to_usd(budget_micro):.4f}."
                    )
            conn.execute(
                """
                INSERT INTO image_operations (
                    operation_id, project_id, target_type, target_id, target_slot,
                    operation, idempotency_key, requested_n, reserved_micro_usd,
                    estimated_cost_usd, estimate_status, is_unverified, job_id,
                    state, error_message, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    job_id = COALESCE(excluded.job_id, image_operations.job_id),
                    state = excluded.state,
                    error_message = COALESCE(excluded.error_message, image_operations.error_message),
                    updated_at = excluded.updated_at
                """,
                (
                    op_id,
                    project_id,
                    target_type,
                    target_id,
                    target_slot,
                    operation,
                    idempotency_key,
                    int(requested_n),
                    reserve_micro,
                    micro_to_usd(reserve_micro),
                    est_status,
                    is_unverified,
                    job_id,
                    state,
                    error_message[:400] if error_message else None,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM image_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            conn.execute("COMMIT")
            return dict(row) if row else {"operation_id": op_id, "idempotency_key": idempotency_key}
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def update_image_operation_status(
        self,
        idempotency_key: str,
        state: str,
        *,
        job_id: str | None = None,
        error_message: str | None = None,
        only_unbound: bool = False,
    ) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if job_id is not None:
                conn.execute(
                    """
                    UPDATE image_operations
                    SET state = ?, job_id = ?, error_message = ?, updated_at = ?
                    WHERE idempotency_key = ? AND (NOT ? OR COALESCE(job_id, '') = '')
                    """,
                    (state, job_id, error_message[:400] if error_message else None, now, idempotency_key, only_unbound),
                )
            else:
                conn.execute(
                    """
                    UPDATE image_operations
                    SET state = ?, error_message = ?, updated_at = ?
                    WHERE idempotency_key = ? AND (NOT ? OR COALESCE(job_id, '') = '')
                    """,
                    (state, error_message[:400] if error_message else None, now, idempotency_key, only_unbound),
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def pending_image_asset_ids(self, project_id: str) -> set[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT DISTINCT target_id FROM image_operations
                WHERE project_id = ? AND target_type = 'asset' AND target_slot IS NULL
                  AND operation = 'generate'
                  AND state IN ('submitting', 'unknown_submit') AND COALESCE(job_id, '') = ''
                """,
                (project_id,),
            )
            return {row["target_id"] for row in rows}
        finally:
            conn.close()

    def get_image_operation_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM image_operations WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def reconcile_image_job(
        self, job: dict[str, Any], *, idempotency_key: str | None = None, resumed: bool = False,
    ) -> None:
        job_id, state = job.get("job_id"), job.get("status")
        if not isinstance(job_id, str) or not job_id or not isinstance(state, str) or not state:
            return
        error = job.get("error_message")
        conn = self._connect()
        try:
            conn.execute(
                """
                UPDATE image_operations
                SET job_id = ?, state = ?, error_message = ?, updated_at = ?
                WHERE (job_id = ? OR (idempotency_key = ? AND COALESCE(job_id, '') = ''))
                  AND (COALESCE(job_id, '') = '' OR state NOT IN ('succeeded', 'failed') OR state = ?)
                  AND (state != 'partial' OR ? NOT IN ('failed', 'unknown_submit', 'download_failed'))
                  AND (
                    ? OR state NOT IN ('partial', 'download_failed', 'unknown_submit')
                    OR COALESCE(job_id, '') = '' OR ? NOT IN ('queued', 'submitting', 'running', 'downloading')
                  )
                """,
                (
                    job_id, state, str(error)[:400] if error else None, time.time(), job_id, idempotency_key,
                    state, state, resumed, state,
                ),
            )
        finally:
            conn.close()

    def get_budget_summary(self, project_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            c_placeholders = ",".join("?" for _ in LEDGER_COMMITTED_STATES)
            tot = conn.execute(
                f"""
                SELECT COALESCE(SUM(reserved_micro_usd), 0) AS total_micro
                FROM operations
                WHERE project_id = ? AND state IN ({c_placeholders})
                """,
                (project_id, *LEDGER_COMMITTED_STATES),
            ).fetchone()
            img_tot = conn.execute(
                """
                SELECT COALESCE(SUM(reserved_micro_usd), 0) AS img_micro,
                       COALESCE(MAX(is_unverified), 0) AS has_unverified
                FROM image_operations
                WHERE project_id = ? AND state NOT IN ('failed', 'cancelled')
                """,
                (project_id,),
            ).fetchone()
            img_ops = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM image_operations WHERE project_id = ? ORDER BY created_at DESC LIMIT 50",
                    (project_id,),
                ).fetchall()
            ]
            depths = {
                r["shot_id"]: int(r["depth"])
                for r in conn.execute(
                    "SELECT shot_id, depth FROM shot_meta WHERE project_id = ?",
                    (project_id,),
                ).fetchall()
            }
            tier_depths: dict[str, dict[str, int]] = {}
            for r in conn.execute(
                """
                SELECT shot_id,
                       SUM(CASE WHEN LOWER(tier) = 'draft' THEN 1 ELSE 0 END) AS draft_cnt,
                       SUM(CASE WHEN LOWER(tier) != 'draft' THEN 1 ELSE 0 END) AS upgrade_cnt
                FROM operations
                WHERE project_id = ? AND depth_counted = 1 AND state != 'cancelled'
                GROUP BY shot_id
                """,
                (project_id,),
            ).fetchall():
                tier_depths[r["shot_id"]] = {
                    "draft": int(r["draft_cnt"] or 0),
                    "upgrade": int(r["upgrade_cnt"] or 0),
                }
            ops = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM operations WHERE project_id = ? ORDER BY created_at DESC LIMIT 50",
                    (project_id,),
                ).fetchall()
            ]
            total_micro = int(tot["total_micro"] or 0)
            img_micro = int(img_tot["img_micro"] or 0) if img_tot else 0
            img_unverified = bool(img_tot["has_unverified"]) if img_tot else False
            return {
                "scope": "local_cli_estimated_usd_only",
                "committed_micro_usd": total_micro,
                "committed_usd": micro_to_usd(total_micro),
                "image_committed_micro_usd": img_micro,
                "image_committed_usd": micro_to_usd(img_micro),
                "image_has_unverified": img_unverified,
                "total_estimated_usd": micro_to_usd(total_micro + img_micro),
                "shot_depths": depths,
                "shot_tier_depths": tier_depths,
                "operations": ops,
                "image_operations": img_ops,
            }
        finally:
            conn.close()

"""Persistence for recognition corrections and family handoff orders."""
from uuid import uuid4

from psycopg.types.json import Jsonb

from src.domain.recognition import ORIGINAL, PENDING


def insert_correction(conn, run_id, sample_id, wrong_family, reason, actor_id):
    created = conn.execute(
        """INSERT INTO recognition_corrections
               (id, run_id, sample_id, wrong_family, reason, actor_id)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (run_id, sample_id) DO NOTHING
           RETURNING *""",
        (uuid4(), run_id, sample_id, wrong_family, reason, actor_id),
    ).fetchone()
    if created is not None:
        return created, True
    existing = conn.execute(
        "SELECT * FROM recognition_corrections WHERE run_id=%s AND sample_id=%s",
        (run_id, sample_id),
    ).fetchone()
    return existing, False


def list_corrections(conn, run_id=None):
    if run_id is None:
        return conn.execute(
            "SELECT * FROM recognition_corrections ORDER BY created_at, id"
        ).fetchall()
    return conn.execute(
        "SELECT * FROM recognition_corrections WHERE run_id=%s ORDER BY created_at, id",
        (run_id,),
    ).fetchall()


def generate_order_no():
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"HO-{stamp}-{uuid4().hex[:6].upper()}"


def insert_order(conn, run, family, workstation):
    """Materialize the one handoff order for a batch family (idempotent)."""
    created = conn.execute(
        """INSERT INTO handoff_orders
               (id, order_no, run_id, dataset_id, family, workstation, status, kind)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (run_id, family) DO NOTHING
           RETURNING *""",
        (uuid4(), generate_order_no(), run["id"], run["dataset_id"], family,
         workstation or "splice", PENDING, ORIGINAL),
    ).fetchone()
    if created is not None:
        return created, True
    return get_for_family(conn, run["id"], family), False


def get_for_family(conn, run_id, family, lock=False):
    statement = "SELECT * FROM handoff_orders WHERE run_id=%s AND family=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (run_id, family)).fetchone()


def get_order(conn, order_id, lock=False):
    statement = "SELECT * FROM handoff_orders WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (order_id,)).fetchone()


def list_orders_for_run(conn, run_id):
    return conn.execute(
        "SELECT * FROM handoff_orders WHERE run_id=%s ORDER BY family, created_at, id",
        (run_id,),
    ).fetchall()


def list_all_orders(conn):
    return conn.execute(
        "SELECT * FROM handoff_orders ORDER BY created_at, id"
    ).fetchall()


def mark_signed(conn, order_id, *, kind, actor_id, arc_credential, sha256,
                recognition_snapshot, source_order_id=None, root_order_id=None):
    return conn.execute(
        """UPDATE handoff_orders
           SET status='signed', kind=%s, signed_by=%s, signed_at=now(),
               source_order_id=%s, root_order_id=%s,
               arc_credential=%s, credential_sha256=%s,
               recognition_snapshot=%s, stop_reason=NULL, stopped_at=NULL,
               restored_at=NULL, updated_at=now()
           WHERE id=%s AND status='pending'
           RETURNING *""",
        (kind, actor_id, source_order_id, root_order_id,
         Jsonb(arc_credential), sha256, Jsonb(recognition_snapshot), order_id),
    ).fetchone()


def transition_status(conn, order_id, status, reason=None, *, restored=False):
    if status == "stopped":
        return conn.execute(
            """UPDATE handoff_orders
               SET status='stopped', stop_reason=%s, stopped_at=now(),
                   restored_at=NULL, updated_at=now()
               WHERE id=%s AND status <> 'signed'
               RETURNING *""",
            (reason, order_id),
        ).fetchone()
    if status == "pending" and restored:
        return conn.execute(
            """UPDATE handoff_orders
               SET status='pending', stop_reason=NULL, stopped_at=NULL,
                   restored_at=now(), updated_at=now()
               WHERE id=%s AND status='stopped'
               RETURNING *""",
            (order_id,),
        ).fetchone()
    return conn.execute(
        "UPDATE handoff_orders SET status=%s, updated_at=now() WHERE id=%s RETURNING *",
        (status, order_id),
    ).fetchone()


def approved_clusterings(conn):
    """Every succeeded run with an approve review — one approved clustering per run."""
    return conn.execute(
        """SELECT r.id AS run_id, r.dataset_id, r.report
           FROM runs r
           JOIN reviews v ON v.run_id = r.id AND v.verdict = 'approve'
           WHERE r.state = 'succeeded' AND r.report IS NOT NULL
           ORDER BY r.created_at, r.id"""
    ).fetchall()

"""Cross-batch mutual recognition and arc-signoff continuation services.

Every mutation takes the recognition advisory lock first so a late correction
and a concurrent sign-off serialize: the sign-off re-validates the current
recognition graph while holding the lock, so a link retracted by a correction
can never be landed as a valid continuation.
"""
import hashlib
import logging
from copy import deepcopy
from uuid import UUID

from src.database import pool
from src.domain import recognition as dom
from src.domain.handoff import plan as rack_plan
from src.domain.recognition import (
    ORIGINAL,
    PENDING,
    SIGNED,
    STOPPED,
    TRANSFER,
    family_metadata,
    find_link,
    reconcile_decision,
)
from src.errors import Problem
from src.models import audit, recognition as store, runs as runs_model
from src.models import reviews as reviews_model

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Read helpers
# --------------------------------------------------------------------------- #

def _approved_run(conn, run_id):
    run = runs_model.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    if run["state"] != "succeeded" or run["report"] is None:
        raise Problem(409, "run_not_complete", "Recognition requires a succeeded run with a saved report.")
    review = reviews_model.retrieve(conn, run_id)
    if review is None or review["verdict"] != "approve":
        raise Problem(409, "release_not_approved", "Recognition requires reviewer approval of the clustering.")
    return run


def _graph(conn):
    clusterings = store.approved_clusterings(conn)
    corrections = store.list_corrections(conn)
    return dom.build_graph(clusterings, corrections)


def _graph_payload(graph):
    return {
        "nodes": graph["nodes"],
        "links": graph["links"],
        "components": graph["components"],
        "conflicted_nodes": graph["conflicted_nodes"],
    }


def _order_brief(order):
    return {
        "id": str(order["id"]),
        "order_no": order["order_no"],
        "run_id": str(order["run_id"]),
        "dataset_id": str(order["dataset_id"]),
        "family": order["family"],
        "workstation": order["workstation"],
        "status": order["status"],
        "kind": order["kind"],
        "stop_reason": order["stop_reason"],
    }


def _order_view(order, graph=None, root=None):
    view = dict(order)
    view["id"] = str(order["id"])
    view["run_id"] = str(order["run_id"])
    view["dataset_id"] = str(order["dataset_id"])
    view["signed_by"] = str(order["signed_by"]) if order.get("signed_by") else None
    view["source_order_id"] = str(order["source_order_id"]) if order.get("source_order_id") else None
    view["root_order_id"] = str(order["root_order_id"]) if order.get("root_order_id") else None
    # Stable, domain-readable aliases.
    view["credential"] = order.get("arc_credential")
    view["recognition_credential"] = order.get("recognition_snapshot")
    view["sign_kind"] = order["kind"]
    if graph is not None:
        view["recognition"] = dom.family_state(graph, order["run_id"], order["family"])
    if root is not None:
        view["original_credential"] = {
            "order_id": str(root["id"]),
            "order_no": root["order_no"],
            "kind": root["kind"],
            "signed_at": root["signed_at"],
            "arc_credential": root.get("arc_credential"),
            "recognition_credential": root.get("recognition_snapshot"),
        }
    elif order["kind"] == "transfer" and order.get("root_order_id"):
        # Detail reads resolve the original lazily for callers that need it.
        view["original_credential"] = None
    return view


def graph_view(run_id=None):
    with pool.connection() as conn:
        if run_id is not None:
            if runs_model.retrieve(conn, run_id) is None:
                raise Problem(404, "run_missing", "Run was not found.")
        graph = _graph(conn)
        corrections = store.list_corrections(conn, run_id) if run_id is not None else store.list_corrections(conn)
        orders = store.list_all_orders(conn)
        order_by_family = {(str(o["run_id"]), o["family"]): o for o in orders}
        payload = _graph_payload(graph)
        payload["corrections"] = [
            {
                "id": str(c["id"]), "run_id": str(c["run_id"]),
                "sample_id": c["sample_id"], "wrong_family": c["wrong_family"],
                "reason": c["reason"], "created_at": c["created_at"],
            }
            for c in corrections
        ]
        payload["handoffs"] = [
            _order_brief(order_by_family[(node["run_id"], node["family"])])
            if (node["run_id"], node["family"]) in order_by_family else
            {"run_id": node["run_id"], "family": node["family"], "status": PENDING,
             "kind": ORIGINAL, "materialized": False}
            for node in graph["nodes"]
        ]
        payload["run_id"] = str(run_id) if run_id is not None else None
        return payload


# --------------------------------------------------------------------------- #
# Reconciliation: stop ambiguous handovers, restore still-recognized ones
# --------------------------------------------------------------------------- #

def reconcile_orders(conn, graph):
    changes = {"stopped": [], "restored": []}
    for order in store.list_all_orders(conn):
        decision = reconcile_decision(order, graph)
        if decision is None:
            continue
        new_status, reason = decision
        if new_status == STOPPED:
            updated = store.transition_status(conn, order["id"], STOPPED, reason)
            if updated is not None:
                changes["stopped"].append(_order_brief(updated))
        elif new_status == PENDING:
            updated = store.transition_status(conn, order["id"], PENDING, restored=True)
            if updated is not None:
                changes["restored"].append(_order_brief(updated))
    return changes


def reconcile_all():
    """Re-evaluate every handover against the current recognition graph."""
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (dom.LOCK_KEY,))
        graph = _graph(conn)
        return reconcile_orders(conn, graph)


def _stop_conflicted_and_raise(conn, order_id, detail):
    """Persist the conflict stop even though the sign request then fails."""
    store.transition_status(conn, order_id, STOPPED, "same_batch_family_conflict")
    conn.commit()
    raise Problem(409, "recognition_conflict", detail)


# --------------------------------------------------------------------------- #
# Late correction records
# --------------------------------------------------------------------------- #

def submit_correction(data, actor_id):
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (dom.LOCK_KEY,))
        run = _approved_run(conn, data.run_id)
        records = run["report"]["artifact"]["records"]
        record = next((row for row in records if row["id"] == data.sample_id), None)
        if record is None:
            raise Problem(404, "sample_missing",
                          f"Sample {data.sample_id} is not part of this batch clustering.")
        current_family = record.get("fold_family")
        if not current_family or current_family == "unassigned":
            raise Problem(409, "no_recognition_to_correct",
                          "The paper sample is not assigned to a family in this approved clustering.")
        if data.wrong_family and data.wrong_family != current_family:
            raise Problem(409, "correction_family_mismatch",
                          f"The recorded family for {data.sample_id} is {current_family}; "
                          f"not {data.wrong_family}.")
        correction, created = store.insert_correction(
            conn, data.run_id, data.sample_id,
            data.wrong_family or current_family, data.reason, actor_id,
        )
        graph = _graph(conn)
        changes = reconcile_orders(conn, graph)
        audit.record(
            conn, actor_id, "recognition.corrected", data.run_id,
            {"sample_id": data.sample_id, "family": correction["wrong_family"],
             "created": created,
             "stopped": [o["id"] for o in changes["stopped"]],
             "restored": [o["id"] for o in changes["restored"]]},
        )
        correction_view = {
            "id": str(correction["id"]),
            "run_id": str(correction["run_id"]),
            "sample_id": correction["sample_id"],
            "wrong_family": correction["wrong_family"],
            "reason": correction["reason"],
            "actor_id": str(correction["actor_id"]) if correction.get("actor_id") else None,
            "created_at": correction["created_at"],
        }
        return {
            # Flattened resource fields so the response reads as the created
            # correction record as well as the richer effect envelope.
            **correction_view,
            "correction": correction_view,
            "created": created,
            "graph": _graph_payload(graph),
            "handoffs": changes,
        }


def list_corrections(run_id=None):
    with pool.connection() as conn:
        rows = store.list_corrections(conn, run_id)
    return [
        {
            "id": str(c["id"]), "run_id": str(c["run_id"]),
            "sample_id": c["sample_id"], "wrong_family": c["wrong_family"],
            "reason": c["reason"], "created_at": c["created_at"],
        }
        for c in rows
    ]


# --------------------------------------------------------------------------- #
# Handoff materialization and reads
# --------------------------------------------------------------------------- #

def _resolve_families(data, report):
    metadata = family_metadata(report)
    if data.families:
        requested = list(data.families)
    elif data.family:
        requested = [data.family]
    elif data.capacity is not None:
        plan = rack_plan(report["artifact"]["records"], data.capacity)
        assigned = {row["id"]: row.get("fold_family") for row in report["artifact"]["records"]}
        requested = []
        for item in plan["items"]:
            family = assigned.get(item["id"])
            if family and family != "unassigned" and family not in requested:
                requested.append(family)
    else:
        requested = sorted(metadata, key=lambda f: int(f[1:]) if f[1:].isdigit() else 1 << 30)
    unknown = [f for f in requested if f not in metadata]
    if unknown:
        raise Problem(422, "unknown_family", f"Family not present in this approved clustering: {', '.join(unknown)}")
    return requested


def ensure_handoffs(run_id, data, actor_id=None):
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (dom.LOCK_KEY,))
        run = _approved_run(conn, run_id)
        families = _resolve_families(data, run["report"])
        ensured = []
        for family in families:
            order, created = store.insert_order(conn, run, family, data.workstation)
            ensured.append({"order": order, "created": created})
        graph = _graph(conn)
        changes = reconcile_orders(conn, graph)
        orders = store.list_orders_for_run(conn, run_id)
        if actor_id is not None:
            audit.record(conn, actor_id, "handoffs.ensured", run_id,
                         {"families": families, "workstation": data.workstation,
                          "created": [str(item["order"]["id"]) for item in ensured if item["created"]]})
        return {
            "orders": [_order_view(order, graph) for order in orders],
            "requested_families": families,
            "reconciled": changes,
        }


def list_run_handoffs(run_id):
    with pool.connection() as conn:
        if runs_model.retrieve(conn, run_id) is None:
            raise Problem(404, "run_missing", "Run was not found.")
        graph = _graph(conn)
        orders = store.list_orders_for_run(conn, run_id)
        return [_order_view(order, graph) for order in orders]


def get_handoff(order_id):
    with pool.connection() as conn:
        order = store.get_order(conn, order_id)
        if order is None:
            raise Problem(404, "handoff_missing", "Handoff order was not found.")
        graph = _graph(conn)
        root = None
        if order["kind"] == TRANSFER and order.get("root_order_id"):
            root = store.get_order(conn, order["root_order_id"])
        view = _order_view(order, graph, root=root)
        if root is not None:
            view["original_credential"] = {
                "order_id": str(root["id"]),
                "order_no": root["order_no"],
                "kind": root["kind"],
                "signed_at": root["signed_at"],
                "arc_credential": root.get("arc_credential"),
                "recognition_credential": root.get("recognition_snapshot"),
            }
        return view


def credential_readback(order_id):
    """Read the arc/family credential from the original order (原单回读)."""
    with pool.connection() as conn:
        order = store.get_order(conn, order_id)
        if order is None:
            raise Problem(404, "handoff_missing", "Handoff order was not found.")
        original = order
        if order["kind"] == TRANSFER and order.get("root_order_id"):
            original = store.get_order(conn, order["root_order_id"])
            if original is None:
                raise Problem(409, "credential_origin_missing", "The original credential order is missing.")
        return {
            "handoff_order_id": str(order["id"]),
            "handoff_order_no": order["order_no"],
            "handoff_kind": order["kind"],
            "credential_order_id": str(original["id"]),
            "credential_order_no": original["order_no"],
            "credential_kind": original["kind"],
            "arc_credential": original.get("arc_credential"),
            "recognition_credential": original.get("recognition_snapshot"),
            "credential_sha256": original.get("credential_sha256"),
            "transfer_provenance": {
                "source_order_id": str(order["source_order_id"]) if order.get("source_order_id") else None,
                "root_order_id": str(order["root_order_id"]) if order.get("root_order_id") else None,
            } if order["kind"] == TRANSFER else None,
        }


# --------------------------------------------------------------------------- #
# Sign-off landing (with recognition re-verification)
# --------------------------------------------------------------------------- #

def _extract_raw_credential(data):
    raw = data.credential or data.arc_credential
    if raw is not None:
        return raw
    if data.measurements:
        return {"measurements": [m.model_dump(exclude_none=True) for m in data.measurements]}
    extras = getattr(data, "model_extra", None) or {}
    for key in ("credential", "arc_credential", "arc_readings", "measurements", "arc_readings"):
        if key in extras and extras[key] is not None:
            return extras[key]
    # A single flat arc reading posted alongside the sign request.
    if any(key in extras for key in ("arc_after_open_mm", "arc_mm", "arc")):
        return dict(extras)
    return None


def _apply_original_sign(conn, order, raw_credential, actor_id, note, signer, graph):
    run = runs_model.retrieve(conn, order["run_id"])
    report = run["report"] if run is not None else None
    exemplar = family_metadata(report).get(order["family"], {}).get("exemplar_id")
    try:
        normalized = dom.normalize_arc_credential(raw_credential, default_sample_id=exemplar)
    except ValueError as error:
        raise Problem(422, "invalid_arc_credential", str(error)) from None
    snapshot = dom.original_recognition_snapshot(report, order["run_id"], order["family"], graph)
    updated = store.mark_signed(
        conn, order["id"], kind=ORIGINAL, actor_id=actor_id,
        arc_credential=normalized["credential"], sha256=normalized["sha256"],
        recognition_snapshot=snapshot,
    )
    if updated is None:
        raise Problem(409, "handoff_already_signed", "This handoff was already signed.")
    audit.record(conn, actor_id, "handoff.arc_signed", order["id"],
                 {"run_id": str(order["run_id"]), "family": order["family"],
                  "measurement_count": normalized["credential"]["measurement_count"],
                  "signer": signer, "note": note})
    return _order_view(updated, graph)


def _resolve_root(conn, source):
    root = source
    seen = set()
    while root["kind"] == TRANSFER and root.get("root_order_id"):
        if root["id"] in seen:
            raise Problem(409, "credential_chain_loop", "Transfer credential chain contains a loop.")
        seen.add(root["id"])
        root = store.get_order(conn, root["root_order_id"])
        if root is None:
            raise Problem(409, "credential_origin_missing", "The original credential order is missing.")
    if root["kind"] != ORIGINAL or not root.get("arc_credential"):
        raise Problem(409, "original_credential_missing",
                      "A transfer order cannot mint a new arc credential; its chain must reach an original sign-off.")
    return root


def _apply_transfer_sign(conn, order, source_id, actor_id, note, signer, graph):
    source = store.get_order(conn, source_id, lock=True)
    if source is None:
        raise Problem(404, "source_order_missing", "The previous-shift sign-off order was not found.")
    if source["status"] != SIGNED:
        raise Problem(409, "source_not_signed", "The referenced handoff is not signed yet.")
    if source["id"] == order["id"]:
        raise Problem(422, "invalid_source_order", "A handoff cannot continue from itself.")
    root = _resolve_root(conn, source)

    state = dom.family_state(graph, order["run_id"], order["family"])
    if state["conflicted"]:
        _stop_conflicted_and_raise(
            conn, order["id"],
            "Mutual recognition implicates two families of the same batch; related handovers are stopped.")
    link = find_link(
        graph,
        (order["run_id"], order["family"]),
        (source["run_id"], source["family"]),
    )
    if link is None:
        raise Problem(409, "mutual_recognition_required",
                      "The current recognition graph has no valid mutual link between this family and the source order's family; "
                      "a late correction may have retracted the witness.")

    snapshot = dom.transfer_recognition_snapshot(order, source, link)
    credential = dom.inherited_arc_credential(root)
    updated = store.mark_signed(
        conn, order["id"], kind=TRANSFER, actor_id=actor_id,
        arc_credential=credential, sha256=root.get("credential_sha256") or hashlib.sha256(
            json_dumps(credential).encode()).hexdigest(),
        recognition_snapshot=snapshot,
        source_order_id=source["id"], root_order_id=root["id"],
    )
    if updated is None:
        raise Problem(409, "handoff_already_signed", "This handoff was already signed.")
    audit.record(conn, actor_id, "handoff.transfer_signed", order["id"],
                 {"run_id": str(order["run_id"]), "family": order["family"],
                  "source_order_id": str(source["id"]), "root_order_id": str(root["id"]),
                  "witnesses": link["witnesses"], "signer": signer, "note": note})
    return _order_view(updated, graph, root=root)


def json_dumps(value):
    import json

    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sign_handoff(order_id, data, actor_id):
    """Land a sign-off; the recognition graph is re-verified inside the lock."""
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (dom.LOCK_KEY,))
        order = store.get_order(conn, order_id, lock=True)
        if order is None:
            raise Problem(404, "handoff_missing", "Handoff order was not found.")
        if order["status"] == SIGNED:
            raise Problem(409, "handoff_already_signed", "This handoff order is already signed.")
        if order["status"] == STOPPED:
            raise Problem(409, "handoff_stopped",
                          f"This handoff is stopped ({order['stop_reason'] or 'recognition conflict'}). "
                          "It can only be signed after a correction restores valid mutual recognition.")
        graph = _graph(conn)
        state = dom.family_state(graph, order["run_id"], order["family"])
        if state["conflicted"]:
            _stop_conflicted_and_raise(
                conn, order["id"],
                "Mutual recognition implicates two families of the same batch; related handovers are stopped.")
        if data.source_order_id is not None:
            return _apply_transfer_sign(
                conn, order, data.source_order_id, actor_id, data.note, data.signer, graph,
            )
        return _apply_original_sign(
            conn, order, _extract_raw_credential(data), actor_id, data.note, data.signer, graph,
        )


def continue_order(order_id, source_order_id, note, signer, actor_id):
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (dom.LOCK_KEY,))
        order = store.get_order(conn, order_id, lock=True)
        if order is None:
            raise Problem(404, "handoff_missing", "Handoff order was not found.")
        if order["status"] == SIGNED:
            raise Problem(409, "handoff_already_signed", "This handoff order is already signed.")
        if order["status"] == STOPPED:
            raise Problem(409, "handoff_stopped",
                          f"This handoff is stopped ({order['stop_reason'] or 'recognition conflict'}).")
        graph = _graph(conn)
        state = dom.family_state(graph, order["run_id"], order["family"])
        if state["conflicted"]:
            _stop_conflicted_and_raise(conn, order["id"], "The recognition component is ambiguous.")
        return _apply_transfer_sign(conn, order, source_order_id, actor_id, note, signer, graph)


def continue_family(run_id, data, actor_id):
    """Ensure the family handoff exists, then land the transfer sign."""
    ensure_payload = ensure_handoffs(
        run_id,
        # Build a tiny compatible create payload without importing the schema cycle.
        _FamilyEnsure(data.family, data.workstation),
        actor_id=actor_id,
    )
    target = next(
        (order for order in ensure_payload["orders"]
         if order["family"] == data.family and order["workstation"] == data.workstation),
        None,
    )
    if target is None:
        # The unique key is (run_id, family); fall back to any view of the family.
        target = next((order for order in ensure_payload["orders"] if order["family"] == data.family), None)
    if target is None:
        raise Problem(404, "handoff_missing", "Family handoff could not be materialized.")
    return continue_order(UUID(target["id"]), data.source_order_id, data.note, data.signer, actor_id)


def _ensure_family_order_id(run_id, family, workstation="splice", actor_id=None):
    payload = ensure_handoffs(run_id, _FamilyEnsure(family, workstation), actor_id=actor_id)
    target = next((o for o in payload["orders"] if o["family"] == family), None)
    if target is None:
        raise Problem(404, "handoff_missing", "Family handoff could not be materialized.")
    return UUID(target["id"])


def sign_family(run_id, family, data, actor_id):
    """Family-addressed sign: materialize the handoff then land the sign."""
    order_id = _ensure_family_order_id(run_id, family, actor_id=actor_id)
    return sign_handoff(order_id, data, actor_id)


def continue_family_by_path(run_id, family, source_order_id, note, signer, actor_id):
    """Path-addressed family continuation."""
    order_id = _ensure_family_order_id(run_id, family, actor_id=actor_id)
    return continue_order(order_id, source_order_id, note, signer, actor_id)


class _FamilyEnsure:
    """Minimal duck-typed HandoffCreate for ensure_handoffs."""

    def __init__(self, family, workstation):
        self.families = None
        self.family = family
        self.workstation = workstation
        self.capacity = None

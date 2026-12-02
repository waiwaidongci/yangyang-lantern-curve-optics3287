"""Cross-batch family mutual recognition.

A *batch* is one imported observation dataset and a *approved clustering* is the
single succeeded, reviewer-approved run used for that batch.  Family numbers
(``F1``, ``F2``, ...) are only meaningful inside that run, so every family is
addressed as the pair ``(run_id, family)``.

The same physical paper sample (the observation ``id`` / 样片号) assigned to a
real family in two approved clusterings is the only witness that can make the
two families mutually recognized.  A late correction record retracts one such
assignment edge; the recognition graph is therefore always recomputed from the
immutable run reports plus the current correction overlay.

The rules implemented here are pure data transformations so the whole
recognition policy can be exercised without a database.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math

FAMILY_PATTERN = r"^F[0-9]+$"
LOCK_KEY = 91102711  # advisory transaction lock serializing recognition mutations

PENDING = "pending"
SIGNED = "signed"
STOPPED = "stopped"

ORIGINAL = "original"  # 原量弧签收单：自带量弧凭据
TRANSFER = "transfer"  # 转签单：沿互认接续，凭据回指原单


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def family_metadata(report):
    """Return ``{fold_family: diagnostics family metadata}`` for a run report."""
    return {
        item["fold_family"]: item
        for item in (report or {}).get("diagnostics", {}).get("families", [])
        if item.get("fold_family")
    }


def family_member_ids(report, family):
    return [
        row["id"]
        for row in (report or {}).get("artifact", {}).get("records", [])
        if row.get("fold_family") == family
    ]


def _node_key(run_id, family):
    return (str(run_id), str(family))


def build_graph(clusterings, corrections):
    """Build the cross-batch recognition graph.

    ``clusterings`` is an iterable of ``{"run_id", "dataset_id", "report"}``
    (only approved runs should be passed).  ``corrections`` is an iterable of
    ``{"run_id", "sample_id", "wrong_family"}`` rows; each row retracts the
    recorded ``(run_id, sample_id)`` assignment.

    Returns a dict with ``nodes``, ``links``, ``components`` and lookup indexes.
    """
    # A correction retracts the recorded ``(run_id, sample_id)`` assignment.
    retracted = {(str(c["run_id"]), str(c["sample_id"])) for c in corrections if c.get("sample_id")}

    nodes = {}
    sample_occurrences = defaultdict(list)

    for clustering in clusterings:
        run_id = str(clustering["run_id"])
        dataset_id = clustering.get("dataset_id")
        report = clustering.get("report") or {}
        metadata = family_metadata(report)
        for family, meta in metadata.items():
            nodes[_node_key(run_id, family)] = {
                "run_id": run_id,
                "dataset_id": str(dataset_id) if dataset_id is not None else None,
                "family": family,
                "exemplar_id": meta.get("exemplar_id"),
                "fit_members": meta.get("fit_members"),
                "radius": meta.get("radius"),
                "span_median_mm": meta.get("span_median_mm"),
            }
        for row in report.get("artifact", {}).get("records", []):
            family = row.get("fold_family")
            if not family or family == "unassigned":
                continue
            sample_id = str(row["id"])
            if (run_id, sample_id) in retracted:
                # 迟到的认错记录撤掉了这条错认，该纸样不再为互认作证。
                continue
            sample_occurrences[sample_id].append((run_id, family))

    edge_map = {}
    for sample_id, occurrences in sample_occurrences.items():
        # A sample has at most one assignment per run (ids are unique in a batch).
        unique_occurrences = sorted(set(occurrences))
        for i in range(len(unique_occurrences)):
            for j in range(i + 1, len(unique_occurrences)):
                left, right = sorted((unique_occurrences[i], unique_occurrences[j]))
                if left[0] == right[0]:
                    # 同批两个族之间不构成跨班互认。
                    continue
                key = f"{left[0]}|{left[1]}~~{right[0]}|{right[1]}"
                edge = edge_map.get(key)
                if edge is None:
                    edge = {
                        "key": key,
                        "a": {"run_id": left[0], "family": left[1]},
                        "b": {"run_id": right[0], "family": right[1]},
                        "witnesses": [],
                    }
                    edge_map[key] = edge
                if sample_id not in edge["witnesses"]:
                    edge["witnesses"].append(sample_id)

    links = []
    for edge in edge_map.values():
        edge["witnesses"].sort()
        edge["witness_count"] = len(edge["witnesses"])
        links.append(edge)
    links.sort(key=lambda edge: edge["key"])

    # Union-find over every family node, but only linked nodes form components.
    parent = {key: key for key in nodes}

    def find(key):
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != key:
            parent[key], key = parent[key], parent[key]
        return root

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for edge in links:
        union(_node_key(edge["a"]["run_id"], edge["a"]["family"]),
              _node_key(edge["b"]["run_id"], edge["b"]["family"]))

    groups = defaultdict(list)
    linked_nodes = set()
    for edge in links:
        linked_nodes.add(_node_key(edge["a"]["run_id"], edge["a"]["family"]))
        linked_nodes.add(_node_key(edge["b"]["run_id"], edge["b"]["family"]))
    for key in linked_nodes:
        groups[find(key)].append(key)

    components = []
    node_component = {}
    conflicted_nodes = set()
    for component_id, (root, members) in enumerate(sorted(groups.items(), key=lambda item: min(item[1]))):
        members = sorted(members)
        by_run = defaultdict(list)
        for key in members:
            by_run[key[0]].append(key[1])
        same_batch = {
            run_id: sorted(set(families))
            for run_id, families in by_run.items()
            if len(set(families)) >= 2
        }
        ambiguous = bool(same_batch)
        component = {
            "component_id": component_id,
            "nodes": [
                {"run_id": run_id, "family": family}
                for run_id, family in members
            ],
            "ambiguous": ambiguous,
            "same_batch_families": same_batch,
        }
        components.append(component)
        for key in members:
            node_component[key] = component_id
            if ambiguous:
                conflicted_nodes.add(key)

    node_links = defaultdict(list)
    for edge in links:
        node_links[_node_key(edge["a"]["run_id"], edge["a"]["family"])].append(edge)
        node_links[_node_key(edge["b"]["run_id"], edge["b"]["family"])].append(edge)

    node_views = []
    for key in sorted(nodes):
        run_id, family = key
        incident = node_links.get(key, [])
        node_views.append({
            **nodes[key],
            "link_count": len(incident),
            "mutual": bool(incident),
            "conflicted": key in conflicted_nodes,
            "component_id": node_component.get(key),
        })

    return {
        "nodes": node_views,
        "links": links,
        "components": components,
        "node_links": {
            f"{run_id}|{family}": [edge["key"] for edge in edges]
            for (run_id, family), edges in node_links.items()
        },
        "conflicted_nodes": [f"{r}|{f}" for r, f in sorted(conflicted_nodes)],
    }


def family_state(graph, run_id, family):
    """Live recognition state for one scoped family."""
    key = _node_key(run_id, family)
    link_keys = graph.get("node_links", {}).get(f"{key[0]}|{key[1]}", [])
    links_by_key = {edge["key"]: edge for edge in graph["links"]}
    links = [links_by_key[k] for k in link_keys]
    component_id = None
    conflicted = False
    for component in graph["components"]:
        if any(node["run_id"] == key[0] and node["family"] == key[1] for node in component["nodes"]):
            component_id = component["component_id"]
            conflicted = component["ambiguous"]
            break
    return {
        "run_id": key[0],
        "family": key[1],
        "mutual": bool(links),
        "conflicted": conflicted,
        "component_id": component_id,
        "links": links,
    }


def find_link(graph, left, right):
    """Return the current link between two scoped family nodes, if any."""
    left_key = _node_key(*left) if isinstance(left, tuple) else _node_key(left["run_id"], left["family"])
    right_key = _node_key(*right) if isinstance(right, tuple) else _node_key(right["run_id"], right["family"])
    for edge in graph["links"]:
        endpoints = {
            _node_key(edge["a"]["run_id"], edge["a"]["family"]),
            _node_key(edge["b"]["run_id"], edge["b"]["family"]),
        }
        if endpoints == {left_key, right_key}:
            return edge
    return None


def reconcile_decision(order, graph):
    """Decide the persisted status transition for one handoff order.

    Returns ``(new_status, reason)`` when a transition is needed or ``None``.
    Signed orders are immutable and never reconciled.
    """
    status = order["status"]
    if status == SIGNED:
        return None
    state = family_state(graph, order["run_id"], order["family"])
    if state["conflicted"]:
        if status != STOPPED:
            return STOPPED, "same_batch_family_conflict"
        return None
    if status == STOPPED:
        # 只恢复仍能互认的待签交接；其余保持停止并刷新原因。
        if state["mutual"]:
            return PENDING, None
        return STOPPED, "no_mutual_recognition"
    return None


def normalize_arc_credential(payload, default_sample_id=None):
    """Normalize a workstation arc-measurement payload into a frozen credential.

    Accepts a canonical ``{"measurements": [...]}`` document, a bare list of
    readings, or a single reading dict.  Every reading must carry a sample id
    (falling back to the family exemplar) and a finite arc length within the
    project's physical range.
    """
    if payload is None:
        raise ValueError("arc_credential is required for an original arc sign-off.")
    if isinstance(payload, (list, tuple)):
        raw_readings = list(payload)
        source = None
        measured_at = None
    elif isinstance(payload, dict):
        source = payload.get("source") or payload.get("instrument")
        measured_at = payload.get("measured_at") or payload.get("measuredAt")
        raw_readings = (
            payload.get("measurements")
            or payload.get("readings")
            or payload.get("arcs")
            or payload.get("arc_readings")
        )
        if raw_readings is None:
            # A single reading shaped like {sample_id, arc_after_open_mm: ...}.
            if any(k in payload for k in ("arc_after_open_mm", "arc_mm", "arc")):
                raw_readings = [payload]
            else:
                raise ValueError("arc_credential must contain at least one arc measurement.")
    else:
        raise ValueError("arc_credential must be an object or a list of measurements.")

    if not isinstance(raw_readings, (list, tuple)) or not raw_readings:
        raise ValueError("arc_credential must contain at least one arc measurement.")

    measurements = []
    for index, reading in enumerate(raw_readings):
        if not isinstance(reading, dict):
            raise ValueError(f"Arc measurement #{index + 1} must be an object.")
        sample_id = reading.get("sample_id") or reading.get("id") or default_sample_id
        arc = reading.get("arc_after_open_mm", reading.get("arc_mm", reading.get("arc")))
        if sample_id is None or not str(sample_id):
            raise ValueError(f"Arc measurement #{index + 1} is missing the paper sample id.")
        try:
            arc_value = float(arc)
        except (TypeError, ValueError):
            raise ValueError(f"Arc measurement for {sample_id} has no numeric arc length.") from None
        if not math.isfinite(arc_value) or not (20 <= arc_value <= 1500):
            raise ValueError(f"Arc length for {sample_id} must be within 20–1500 mm.")
        item = {
            "sample_id": str(sample_id),
            "arc_after_open_mm": round(arc_value, 3),
        }
        for field in ("span_mm", "collapsed_mm", "edge_offset_mm", "template_series"):
            if field in reading and reading[field] is not None:
                value = reading[field]
                if field.endswith("_mm"):
                    try:
                        item[field] = round(float(value), 3)
                    except (TypeError, ValueError):
                        pass
                else:
                    item[field] = str(value)[:32]
        measurements.append(item)

    canonical = {
        "measurements": measurements,
        "measurement_count": len(measurements),
    }
    if source:
        canonical["source"] = str(source)[:64]
    if measured_at:
        canonical["measured_at"] = str(measured_at)[:40]
    # The digest authenticates the measurement content; the normalization
    # timestamp is bookkeeping metadata and must not change the credential hash.
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    canonical["normalized_at"] = now_iso()
    return {"credential": canonical, "sha256": digest}


def original_recognition_snapshot(report, run_id, family, graph=None):
    """Freeze the family-recognition basis as it stands for an original order."""
    metadata = family_metadata(report).get(family, {})
    state = family_state(graph, run_id, family) if graph is not None else None
    return {
        "mode": ORIGINAL,
        "captured_at": now_iso(),
        "run_id": str(run_id),
        "family": family,
        "clustering": {
            "dataset_sha256": (report or {}).get("dataset_sha256"),
            "xi": (report or {}).get("diagnostics", {}).get("xi"),
            "seed": (report or {}).get("diagnostics", {}).get("seed"),
            "family_metadata": metadata,
            "member_sample_ids": family_member_ids(report, family),
        },
        "current_links": state["links"] if state else [],
    }


def transfer_recognition_snapshot(target_order, source_order, link):
    """Freeze the verified mutual-recognition evidence at transfer landing."""
    return {
        "mode": TRANSFER,
        "captured_at": now_iso(),
        "target": {"run_id": str(target_order["run_id"]), "family": target_order["family"]},
        "source": {
            "order_id": str(source_order["id"]),
            "order_no": source_order.get("order_no"),
            "run_id": str(source_order["run_id"]),
            "family": source_order["family"],
            "kind": source_order.get("kind"),
        },
        "mutual_link": deepcopy(link),
        "verified": True,
    }


def inherited_arc_credential(root_order):
    """Copy the root original order's arc credential with provenance."""
    credential = deepcopy(root_order["arc_credential"])
    if not isinstance(credential, dict):
        credential = {"measurements": []}
    credential["provenance"] = {
        "credential_kind": ORIGINAL,
        "root_order_id": str(root_order["id"]),
        "root_order_no": root_order.get("order_no"),
        "signed_at": root_order.get("signed_at").isoformat()
        if hasattr(root_order.get("signed_at"), "isoformat") else root_order.get("signed_at"),
        "copied_at": now_iso(),
    }
    return credential

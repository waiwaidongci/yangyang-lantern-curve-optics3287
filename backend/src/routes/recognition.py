"""Cross-batch family mutual recognition, correction and arc sign-off routes."""
from uuid import UUID

from fastapi import APIRouter, Depends

from src.security import current_user
from src.schemas.recognition import (
    ContinueInput,
    CorrectionInput,
    CorrectionPathInput,
    FamilyContinueInput,
    HandoffCreate,
    SignInput,
)
from src.services import recognition as service

router = APIRouter(tags=["Cross-batch family recognition"])


def _ensure_payload(data: HandoffCreate | None) -> HandoffCreate:
    return data or HandoffCreate()


def _handoff_create_response(payload: HandoffCreate, envelope: dict) -> dict:
    """Return the created resource (or the primary requested family) at top level
    while retaining the full ``orders`` list and reconciliation changes."""
    orders = envelope.get("orders") or []
    if not orders:
        return envelope
    requested = payload.family
    if requested is None and payload.families and len(payload.families) == 1:
        requested = payload.families[0]
    primary = None
    if requested is not None:
        primary = next((o for o in orders if o.get("family") == requested), None)
    if primary is None:
        primary = orders[0]
    return {**primary, "orders": orders, "requested_families": envelope.get("requested_families"),
            "reconciled": envelope.get("reconciled")}


# --------------------------------------------------------------------------- #
# Recognition graph (read model of the mutual-recognition rules)
# --------------------------------------------------------------------------- #

@router.get("/recognition/graph")
@router.get("/recognition/mutual-recognitions")
@router.get("/mutual-recognitions")
def recognition_graph(_user=Depends(current_user)):
    return service.graph_view()


@router.get("/runs/{run_id}/mutual-recognitions")
@router.get("/runs/{run_id}/family-recognition")
def run_recognition_graph(run_id: UUID, _user=Depends(current_user)):
    return service.graph_view(run_id)


# --------------------------------------------------------------------------- #
# Late paper-pattern misidentification corrections
# --------------------------------------------------------------------------- #

@router.post("/recognition/corrections", status_code=201)
@router.post("/recognition-corrections", status_code=201)
def submit_correction(data: CorrectionInput, user=Depends(current_user)):
    return service.submit_correction(data, user["id"])


@router.get("/recognition/corrections")
@router.get("/recognition-corrections")
def list_corrections(_user=Depends(current_user)):
    return service.list_corrections()


@router.post("/runs/{run_id}/recognition-corrections", status_code=201)
@router.post("/runs/{run_id}/corrections", status_code=201)
def submit_run_scoped_correction(
    run_id: UUID, data: CorrectionPathInput, user=Depends(current_user)
):
    return service.submit_correction(
        CorrectionInput(run_id=run_id, sample_id=data.sample_id,
                        wrong_family=data.wrong_family, reason=data.reason),
        user["id"],
    )


# --------------------------------------------------------------------------- #
# Pending handoff orders for a batch's families
# --------------------------------------------------------------------------- #

@router.post("/runs/{run_id}/handoffs", status_code=201)
@router.post("/runs/{run_id}/arc-handoffs", status_code=201)
@router.post("/runs/{run_id}/handoff-orders", status_code=201)
@router.post("/runs/{run_id}/release/shade-template-checks/handoffs", status_code=201)
def create_handoffs(run_id: UUID, data: HandoffCreate | None = None,
                    user=Depends(current_user)):
    payload = _ensure_payload(data)
    envelope = service.ensure_handoffs(run_id, payload, user["id"])
    return _handoff_create_response(payload, envelope)


@router.get("/runs/{run_id}/handoffs")
@router.get("/runs/{run_id}/arc-signoffs")
@router.get("/runs/{run_id}/handoff-orders")
@router.get("/runs/{run_id}/release/shade-template-checks/handoffs")
def list_handoffs(run_id: UUID, _user=Depends(current_user)):
    return service.list_run_handoffs(run_id)


@router.post("/runs/{run_id}/family-handoffs/continue")
def continue_family_handoff(run_id: UUID, data: FamilyContinueInput, user=Depends(current_user)):
    return service.continue_family(run_id, data, user["id"])


@router.post("/runs/{run_id}/families/{family}/sign")
def sign_family_handoff(run_id: UUID, family: str, data: SignInput, user=Depends(current_user)):
    return service.sign_family(run_id, family, data, user["id"])


@router.post("/runs/{run_id}/families/{family}/continue")
def continue_family_by_path(
    run_id: UUID, family: str, data: ContinueInput, user=Depends(current_user)
):
    return service.continue_family_by_path(
        run_id, family, data.source_order_id, data.note, data.signer, user["id"]
    )


# --------------------------------------------------------------------------- #
# Individual handoff order read / sign / transfer
# --------------------------------------------------------------------------- #

@router.get("/handoffs/{order_id}")
@router.get("/handoff-orders/{order_id}")
@router.get("/arc-signoffs/{order_id}")
@router.get("/runs/{run_id}/handoffs/{order_id}")
def get_handoff(order_id: UUID, _user=Depends(current_user)):
    return service.get_handoff(order_id)


@router.get("/handoffs/{order_id}/credential")
@router.get("/arc-signoffs/{order_id}/credential")
def read_credential(order_id: UUID, _user=Depends(current_user)):
    return service.credential_readback(order_id)


@router.post("/handoffs/{order_id}/sign")
@router.post("/arc-signoffs/{order_id}/sign")
@router.post("/runs/{run_id}/handoffs/{order_id}/sign")
def sign_handoff(order_id: UUID, data: SignInput, user=Depends(current_user)):
    return service.sign_handoff(order_id, data, user["id"])


@router.post("/handoffs/{order_id}/continue")
@router.post("/handoffs/{order_id}/transfer")
@router.post("/arc-signoffs/{order_id}/continue")
@router.post("/runs/{run_id}/handoffs/{order_id}/continue")
def continue_handoff(order_id: UUID, data: ContinueInput, user=Depends(current_user)):
    return service.continue_order(order_id, data.source_order_id, data.note, data.signer, user["id"])

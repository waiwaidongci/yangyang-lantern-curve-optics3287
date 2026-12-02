"""Request contracts for cross-batch recognition and handoff sign-offs."""
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CorrectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    run_id: UUID
    sample_id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    wrong_family: str | None = Field(default=None, min_length=1, max_length=16, pattern=r"^F[0-9]+$")
    reason: str = Field(min_length=1, max_length=600)


class CorrectionPathInput(BaseModel):
    """Correction posted under a run-scoped path; run_id comes from the path."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    sample_id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    wrong_family: str | None = Field(default=None, min_length=1, max_length=16, pattern=r"^F[0-9]+$")
    reason: str = Field(min_length=1, max_length=600)


class HandoffCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    families: list[str] | None = Field(default=None, max_length=64)
    family: str | None = Field(default=None, max_length=16, pattern=r"^F[0-9]+$")
    workstation: str = Field(default="splice", min_length=1, max_length=64)
    capacity: int | None = Field(default=None, ge=0, le=500)


class ArcMeasurementInput(BaseModel):
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    sample_id: str | None = Field(default=None, max_length=48)
    id: str | None = Field(default=None, max_length=48)
    arc_after_open_mm: float | None = Field(default=None, ge=20, le=1500)
    arc_mm: float | None = Field(default=None, ge=20, le=1500)
    arc: float | None = Field(default=None, ge=20, le=1500)
    span_mm: float | None = Field(default=None, ge=20, le=900)
    collapsed_mm: float | None = Field(default=None, ge=1, le=300)
    edge_offset_mm: float | None = Field(default=None, ge=0, le=50)
    template_series: str | None = Field(default=None, max_length=32)


class SignInput(BaseModel):
    """Sign a pending handoff.

    Without ``source_order_id`` this is an original arc-measurement sign-off and
    must carry the arc credential.  With ``source_order_id`` it is a transfer
    (转签) continuing a previous shift's signed order through mutual recognition.
    """

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    credential: dict[str, Any] | list[Any] | None = None
    arc_credential: dict[str, Any] | list[Any] | None = None
    measurements: list[ArcMeasurementInput] | None = None
    source_order_id: UUID | None = None
    note: str | None = Field(default=None, max_length=600)
    signer: str | None = Field(default=None, max_length=80)


class ContinueInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_order_id: UUID
    note: str | None = Field(default=None, max_length=600)
    signer: str | None = Field(default=None, max_length=80)


class FamilyContinueInput(BaseModel):
    """Convenience continuation addressed by the current batch family."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    family: str = Field(min_length=1, max_length=16, pattern=r"^F[0-9]+$")
    source_order_id: UUID
    workstation: str = Field(default="splice", min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=600)
    signer: str | None = Field(default=None, max_length=80)

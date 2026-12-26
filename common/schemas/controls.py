"""Finite provider requests. Never transport CLI arguments or credentials."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ControlSnapshot(BaseModel):
    """The version identifies one running agent and one local state revision."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: UUID
    local_hold: bool = Field(strict=True)
    cpu_limit: float = Field(strict=True, ge=0)
    memory_limit_mb: int = Field(strict=True, ge=0)


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: UUID
    action: Literal["pause", "resume", "drain", "resources", "stop-all"]
    cpu: float | None = Field(default=None, strict=True, ge=0)
    memory_mb: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def check_limits(self):
        if self.action == "resources":
            if self.cpu is None or self.memory_mb is None:
                raise ValueError("Both CPU and memory are required")
        elif self.cpu is not None or self.memory_mb is not None:
            raise ValueError("Limits only apply to resources")
        return self

    def permitted(self, snapshot: ControlSnapshot) -> bool:
        if self.version != snapshot.version:
            return False
        if self.action == "resources":
            return self.cpu <= snapshot.cpu_limit and self.memory_mb <= snapshot.memory_limit_mb
        return self.action == "stop-all" or not snapshot.local_hold


class ControlRecord(ControlRequest):
    id: UUID
    requested_at: datetime
    expires_at: datetime
    status: Literal["PENDING", "SENT", "APPLIED", "REJECTED", "FAILED", "EXPIRED", "UNCONFIRMED"]


class ControlResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    status: Literal["APPLIED", "REJECTED", "FAILED"]

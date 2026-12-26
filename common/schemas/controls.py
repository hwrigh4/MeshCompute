"""Finite provider requests. Never transport CLI arguments or credentials."""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from common.schemas.profiles import Profile


class ControlSnapshot(BaseModel):
    """The version identifies one running agent and one local state revision."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: UUID
    local_profiles: frozenset[Profile] | None = None
    local_hold: bool = Field(strict=True)
    cpu_limit: float = Field(strict=True, ge=0)
    memory_limit_mb: int = Field(strict=True, ge=0)


class ControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: UUID
    action: Literal["pause", "resume", "drain", "resources", "stop-all", "profiles"]
    profiles: frozenset[Profile] | None = None
    cpu: float | None = Field(default=None, strict=True, ge=0)
    memory_mb: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def check_limits(self):
        if (self.action == "profiles") != (self.profiles is not None):
            raise ValueError("Only profiles requests take a required profile set")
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
        if self.action == "profiles":
            return snapshot.local_profiles is not None and self.profiles <= snapshot.local_profiles
        return self.action == "stop-all" or not snapshot.local_hold


class ControlRecord(ControlRequest):
    # Legacy workers forbid extra keys in delivered commands.
    @model_serializer(mode="wrap")
    def compatible(self, serialize):
        values = serialize(self)
        if self.profiles is None:
            values.pop("profiles", None)
        return values

    id: UUID
    requested_at: datetime
    expires_at: datetime
    status: Literal["PENDING", "SENT", "APPLIED", "REJECTED", "FAILED", "EXPIRED", "UNCONFIRMED"]


class ControlResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    status: Literal["APPLIED", "REJECTED", "FAILED"]

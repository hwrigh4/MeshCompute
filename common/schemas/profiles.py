"""Closed wire vocabulary. Engine and OCI implementation stay provider-side."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Profile = Literal["standard", "sandboxed"]
Engine = Literal["podman", "docker"]
OCIRuntime = Literal["crun", "runc", "runsc"]
STANDARD = frozenset({"standard"})


class ExecutionProfiles(BaseModel):
    model_config = ConfigDict(extra="forbid")
    engine: Engine | None = None
    rootless: bool | None = Field(default=None, strict=True)
    supported: frozenset[Profile]
    permitted: frozenset[Profile]
    effective: frozenset[Profile]
    diagnostics: dict[Profile, Annotated[str, Field(max_length=200)]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def consistent(self):
        if self.effective != self.supported & self.permitted:
            raise ValueError("Effective profiles must match supported and permitted profiles")
        if self.supported and (not self.engine or (self.engine == "podman" and not self.rootless)):
            raise ValueError("Missing usable engine")
        if "sandboxed" in self.supported and self.engine != "podman":
            raise ValueError("Sandbox requires rootless Podman")
        return self

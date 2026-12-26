from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from common.schemas.controls import ControlRecord, ControlSnapshot
from common.schemas.workers import WorkerStatus

Password = Annotated[SecretStr, Field(min_length=15, max_length=256)]


class ProviderCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
    password: Password

    @field_validator("username")
    @classmethod
    def normalize(cls, name: str) -> str:
        return name.lower()


class PasswordChange(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    current_password: Password
    new_password: Password


class ProviderView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    username: str
    created_at: datetime


class Login(BaseModel):
    token: str
    expires_at: datetime


class PendingEnrollment(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    expires_at: datetime


class EnrollmentGrant(PendingEnrollment):
    token: str


class DeviceView(WorkerStatus):
    enrolled_at: datetime
    revoked_at: datetime | None
    control: ControlSnapshot | None
    last_control: ControlRecord | None

from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel

from enums import Platform


def _not_blank(value: str) -> str:
    # Check only; the value is kept as sent so its HMAC matches at verify-challenge.
    if not value.strip():
        raise ValueError("must not be empty or only whitespace")
    return value


NonBlankStr = Annotated[str, AfterValidator(_not_blank)]


class MeData(BaseModel):
    device_id: UUID
    name: str
    platform: str


class MeResponse(BaseModel):
    message: str
    data: MeData


class RegisterRequest(BaseModel):
    name: NonBlankStr
    public_key: str
    platform: Platform
    fingerprint: NonBlankStr


class ChallengeRequest(BaseModel):
    device_id: UUID


class ChallengeVerifyRequest(BaseModel):
    device_id: UUID
    challenge: str
    signature: str
    fingerprint: str

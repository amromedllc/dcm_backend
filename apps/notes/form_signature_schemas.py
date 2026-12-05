from typing import Literal
from ninja import Schema
from pydantic import Field, field_validator


class FormApprovalInput(Schema):
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class FormSignInput(FormApprovalInput):
    signer_name: str = Field(min_length=1, max_length=200)
    consent: Literal[True]

    @field_validator('consent', mode='before')
    @classmethod
    def require_explicit_boolean(cls, value):
        if value is not True:
            raise ValueError('Explicit consent is required')
        return value


class FormPrepareInput(Schema):
    created_note_id: str | None = Field(default=None, min_length=1, max_length=255)

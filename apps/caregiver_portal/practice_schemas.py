from datetime import date
from uuid import UUID

from ninja import Schema
from pydantic import EmailStr, Field, StrictBool, StrictInt, field_validator, model_validator


class AssignmentInput(Schema):
    caregiver_id: int
    program_id: int | None = None
    target_id: int | None = None
    title: str = Field(min_length=1, max_length=200)
    instructions: str = Field(min_length=1, max_length=10000)
    due_date: date

    @field_validator('title', 'instructions')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Enter a title and instructions')
        return value.strip()


class ArchiveInput(Schema):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator('reason')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Enter a reason')
        return value.strip()


class SubmissionInput(Schema):
    request_id: UUID
    practice_date: date
    unable_to_practice: StrictBool = False
    attempts: StrictInt | None = Field(default=None, ge=1, le=100000)
    successes: StrictInt | None = Field(default=None, ge=0, le=100000)
    reason: str = Field(default='', max_length=500)
    notes: str = Field(default='', max_length=5000)

    @model_validator(mode='after')
    def valid_observation(self):
        self.reason = self.reason.strip()
        self.notes = self.notes.strip()
        if self.unable_to_practice:
            if self.attempts is not None or self.successes is not None or not self.reason:
                raise ValueError('Unable to practice requires a reason and no response counts')
        elif self.attempts is None or self.successes is None or self.successes > self.attempts or self.reason:
            raise ValueError('Enter valid attempts and successes; successes cannot exceed attempts')
        return self


class ReviewInput(Schema):
    feedback: str = Field(default='', max_length=5000)


class CaregiverCreateInput(Schema):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)

    @field_validator('first_name', 'last_name')
    @classmethod
    def nonblank_name(cls, value):
        if not value.strip():
            raise ValueError('Enter a name')
        return value.strip()

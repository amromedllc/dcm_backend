from datetime import date
from typing import Literal
from ninja import Schema
from pydantic import Field, HttpUrl, StrictBool, StrictInt, field_validator, model_validator


class Lesson(Schema):
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=20000)
    resource_url: str = Field(default='', max_length=2000)

    @field_validator('title', 'content')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Text cannot be blank')
        return value.strip()

    @field_validator('resource_url')
    @classmethod
    def safe_url(cls, value):
        if value and HttpUrl(value).scheme != 'https':
            raise ValueError('Resources must use HTTPS')
        return value


class Question(Schema):
    prompt: str = Field(min_length=1, max_length=1000)
    options: list[str] = Field(min_length=2, max_length=6)
    correct_option: int = Field(ge=0, le=5)

    @model_validator(mode='after')
    def valid_options(self):
        if not self.prompt.strip() or any(not x.strip() or len(x) > 500 for x in self.options):
            raise ValueError('Questions and options must contain text within the length limits')
        if len(set(x.strip().casefold() for x in self.options)) != len(self.options):
            raise ValueError('Answer options must be distinct')
        if self.correct_option >= len(self.options):
            raise ValueError('Correct answer must reference an option')
        return self


class CourseInput(Schema):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default='', max_length=10000)
    lessons: list[Lesson] = Field(min_length=1, max_length=50)
    questions: list[Question] = Field(default_factory=list, max_length=100)
    criteria: list[str] = Field(default_factory=list, max_length=50)
    pass_percent: int = Field(default=80, ge=1, le=100)
    validity_days: int | None = Field(default=None, ge=1, le=3650)

    @field_validator('title')
    @classmethod
    def title_required(cls, value):
        if not value.strip():
            raise ValueError('Title cannot be blank')
        return value.strip()

    @field_validator('criteria')
    @classmethod
    def criteria_required(cls, value):
        if any(not x.strip() or len(x) > 500 for x in value):
            raise ValueError('Each competency criterion requires text (up to 500 characters)')
        if len(set(x.strip().casefold() for x in value)) != len(value):
            raise ValueError('Competency criteria must be distinct')
        return [x.strip() for x in value]


class AssignInput(Schema):
    course_id: int
    learner_id: int
    due_date: date


class ProgressInput(Schema):
    lesson_index: int = Field(ge=0, le=49)


class AttemptInput(Schema):
    answers: list[StrictInt] = Field(max_length=100)


class AssessmentInput(Schema):
    results: list[StrictBool] = Field(min_length=1, max_length=50, strict=True)
    notes: str = Field(default='', max_length=5000)


class ReasonInput(Schema):
    reason: str = Field(min_length=1, max_length=500)


class StatusInput(Schema):
    status: Literal['published', 'archived']

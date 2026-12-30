from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class LoginRequest(BaseModel):
    login: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=256)


class VerifySourceRequest(BaseModel):
    publisher: str | None = None
    title: str | None = None
    origin_url: str | None = None
    verified: bool = True
    notes: str | None = None


class CreateRevisionRequest(BaseModel):
    source_ids: list[uuid.UUID] = Field(min_length=1)
    policy_id: uuid.UUID | None = None
    title: str | None = None
    issuer: str | None = None
    doc_no: str | None = None
    region_code: str | None = None
    matter_code: str | None = None
    previous_id: uuid.UUID | None = None
    issued_on: date | None = None
    valid_from: date | None = None
    valid_until_exclusive: date | None = None
    date_notes: str | None = None


class ClaimPatchItem(BaseModel):
    claim_id: uuid.UUID
    text: str | None = None
    slot: str | None = None
    subject: str | None = None
    scope: str | None = None
    kind: Literal["direct", "inferred", "gap"] | None = None
    critical: bool | None = None
    group_id: str | None = None
    inference_premise: str | None = None
    missing_info: str | None = None
    risk: Literal["p1_block", "p2_conflict", "p3_inferred", "p4_direct"] | None = None
    block_reasons: list[str] | None = None


class RuleGroupPatchItem(BaseModel):
    group_id: str
    required_claim_ids: list[str]
    required_evidence_ids: list[str]
    rule_key: str | None = None
    rule_version: str | None = None


class PatchRevisionRequest(BaseModel):
    summary: str | None = None
    issued_on: date | None = None
    valid_from: date | None = None
    valid_until_exclusive: date | None = None
    validity_verified: bool | None = None
    date_notes: str | None = None
    repealed_on: date | None = None
    source_ids: list[uuid.UUID] | None = None
    claims: list[ClaimPatchItem] | None = None
    rule_groups: list[RuleGroupPatchItem] | None = None
    coverage_gaps: list[dict[str, Any]] | None = None
    reason: str | None = None


class DecisionItem(BaseModel):
    claim_id: uuid.UUID
    action: Literal["approve", "reject", "resolve", "remove"]
    content_hash: str
    reason: str | None = None
    checked_items: list[str] = Field(default_factory=list)


class SubmitDecisionsRequest(BaseModel):
    items: list[DecisionItem] = Field(min_length=1)
    is_batch: bool = False
    rule_group_hashes: dict[str, str] | None = None


class PublishRevisionRequest(BaseModel):
    confirm: bool = True
    replace_previous_id: uuid.UUID | None = None
    reason: str | None = None


class WithdrawRevisionRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class ConsultReply(BaseModel):
    slot: str | None = None
    value: str | int | float | bool | None = None
    text: str | None = None

    @model_validator(mode="after")
    def validate_value_or_text(self) -> ConsultReply:
        if self.value is None and (self.text is None or not self.text.strip()):
            raise ValueError("reply must provide either value or text")
        if self.value is not None and self.text is not None:
            raise ValueError("reply must provide value or text, not both")
        return self


class ConsultationStreamRequest(BaseModel):
    request_id: uuid.UUID
    turn: int = Field(ge=1, le=20)
    region: str = Field(min_length=1, max_length=64)
    subject: Literal["self", "other"] = "self"
    question: str = Field(min_length=1, max_length=2000)
    facts: dict[str, Any] = Field(default_factory=dict)
    asked_slots: list[str] = Field(default_factory=list)
    reply: ConsultReply | None = None

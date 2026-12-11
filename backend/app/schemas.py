"""API schemas. Decimal fields serialize as strings, so money never becomes a float in JSON."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


RoleLiteral = Literal["owner", "admin", "preparer", "reviewer", "viewer"]
ApiKeyRoleLiteral = Literal["viewer", "preparer", "reviewer"]
ApiKeyScopeLiteral = Literal["read", "write", "imports", "workflows", "reviews"]


class LoginIn(BaseModel):
    email: str
    password: str
    totp_code: str | None = None
    recovery_code: str | None = None


class MeOut(BaseModel):
    user_id: uuid.UUID | None
    org_id: uuid.UUID
    email: str
    name: str
    role: str = "owner"
    mfa_enabled: bool = False
    mfa_required: bool = False


class MfaChallengeIn(BaseModel):
    mfa_token: str
    totp_code: str | None = None
    recovery_code: str | None = None


class MfaSetupOut(BaseModel):
    secret: str
    otpauth_uri: str


class MfaVerifyIn(BaseModel):
    code: str = Field(min_length=6, max_length=16)


class MfaVerifyOut(BaseModel):
    mfa_enabled: bool
    recovery_codes: list[str]


class MfaDisableIn(BaseModel):
    password: str
    code: str = Field(min_length=6, max_length=32)


class PasswordChangeIn(BaseModel):
    current_password: str
    new_password: str = Field(min_length=1, max_length=128)


class PasswordResetRequestIn(BaseModel):
    email: str


class PasswordResetConfirmIn(BaseModel):
    token: str = Field(min_length=10, max_length=1000)
    new_password: str = Field(min_length=1, max_length=128)


class SessionOut(BaseModel):
    id: uuid.UUID
    ip_address: str
    user_agent: str
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    is_current: bool


class UserOut(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    role: str
    is_active: bool
    mfa_enabled: bool
    last_login_at: datetime | None = None


class UserRoleUpdateIn(BaseModel):
    role: RoleLiteral


class InvitationCreateIn(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    role: RoleLiteral = "preparer"


class InvitationOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    expires_at: datetime
    accepted_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime


class InvitationCreatedOut(InvitationOut):
    invite_token: str


class InvitationAcceptIn(BaseModel):
    token: str = Field(min_length=10, max_length=500)
    name: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=128)


class ApiKeyCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: ApiKeyRoleLiteral = "viewer"
    scopes: list[ApiKeyScopeLiteral] = Field(default_factory=lambda: ["read"], min_length=1)
    expires_in_days: int | None = Field(default=None, ge=1, le=365)


class ApiKeyOut(BaseModel):
    id: uuid.UUID
    name: str
    key_prefix: str
    role: str
    scopes: list[str]
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime


class ApiKeyCreatedOut(ApiKeyOut):
    key: str


class PropertyIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    property_type: Literal["retail", "office", "industrial", "mixed", "other"] = "retail"
    address: str = ""
    total_rsf: Decimal | None = Field(default=None, ge=0)
    fiscal_year_end_month: int = Field(default=12, ge=1, le=12)
    reconciliation_status: Literal["not_started", "data_collection", "in_review", "ready", "final"] = "not_started"


class PropertyOut(ORM, PropertyIn):
    id: uuid.UUID
    created_at: datetime


class PeriodIn(BaseModel):
    label: str
    fiscal_year_start: date
    fiscal_year_end: date
    through_date: date


class PeriodOut(ORM, PeriodIn):
    id: uuid.UUID
    property_id: uuid.UUID
    status: str


class TenantIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    suite: str = ""
    rentable_area: Decimal | None = Field(default=None, ge=0)
    lease_start: date | None = None
    lease_end: date | None = None
    allocation_method: Literal["pro_rata", "fixed_pct"] = "pro_rata"
    lease_rule_id: uuid.UUID | None = None


class TenantOut(ORM, TenantIn):
    id: uuid.UUID
    property_id: uuid.UUID


class CategoryIn(BaseModel):
    code: str = Field(min_length=1, max_length=50)
    name: str
    pool: str = Field(min_length=1, max_length=50)
    controllable: bool = False
    variable: bool = False


class CategoryOut(ORM, CategoryIn):
    id: uuid.UUID


class AllocationRuleIn(BaseModel):
    pool: str
    method: Literal["pro_rata", "fixed_pct"]
    denominator_sqft: Decimal | None = None
    fixed_pct: Decimal | None = Field(default=None, ge=0, le=1)
    excluded_categories: list[str] = []
    base_year_amount: Decimal | None = None
    gross_up_enabled: bool = False
    gross_up_target: Decimal | None = Field(default=None, gt=0, le=1)
    gross_up_actual: Decimal | None = Field(default=None, gt=0, le=1)
    cap_kind: Literal["noncumulative", "cumulative", "cpi"] | None = None
    cap_pct: Decimal | None = Field(default=None, ge=0)
    cap_prior_year: Decimal | None = None


class AllocationRuleOut(ORM, AllocationRuleIn):
    id: uuid.UUID


class LeaseRuleIn(BaseModel):
    ref: str = Field(min_length=1, max_length=100)
    admin_fee_pct: Decimal | None = Field(default=None, ge=0, le=1)
    admin_fee_pools: list[str] = []
    admin_fee_order: Literal["after_cap", "before_cap"] | None = None
    unsupported_terms: list[str] = []
    source_ref: str = ""
    notes: str = ""
    pools: list[AllocationRuleIn] = []


class LeaseRuleOut(ORM):
    id: uuid.UUID
    property_id: uuid.UUID
    ref: str
    status: str
    admin_fee_pct: Decimal | None
    admin_fee_pools: list[str]
    admin_fee_order: str | None
    unsupported_terms: list[str]
    source_ref: str
    notes: str
    approved_at: datetime | None
    version: int = 1
    approved_by_name: str | None = None
    tenants: list[str] = []
    pools: list[AllocationRuleOut] = []


class MappingIn(BaseModel):
    category_code: str | None = None
    status: Literal["recoverable", "nonrecoverable", "needs_review"]
    explanation: str = ""
    source_ref: str = ""

    @field_validator("explanation")
    @classmethod
    def strip(cls, v: str) -> str:
        return v.strip()


class BulkMappingIn(MappingIn):
    gl_accounts: list[str] = Field(min_length=1, max_length=500)


class GLAccountOut(BaseModel):
    gl_account: str
    account_name: str
    transaction_count: int
    excluded_count: int = 0
    version: int = 0
    total: Decimal
    mapping_id: uuid.UUID | None
    category_code: str | None
    status: str
    explanation: str
    source_ref: str
    reviewer: str | None
    reviewed_at: datetime | None


class GLTransactionOut(ORM):
    id: uuid.UUID
    gl_account: str
    account_name: str
    txn_date: date
    amount: Decimal
    vendor: str
    description: str
    source_row: int
    import_batch_id: uuid.UUID
    excluded_by_review: bool


class ImportOut(ORM):
    id: uuid.UUID
    kind: str
    status: str
    parser_version: str = "1"
    sha256: str = ""
    row_count: int
    accepted_count: int
    rejected_rows: list
    column_map: dict
    created_at: datetime
    filename: str = ""


class ImportPreview(BaseModel):
    batch: ImportOut
    columns: list[str]
    rows: list[dict]
    required_fields: list[str]
    optional_fields: list[str]
    suggested_map: dict[str, str]
    warnings: list[str]


class CommitIn(BaseModel):
    column_map: dict[str, str]  # field -> source column
    allow_duplicate_file: bool = False


class CommitOut(BaseModel):
    batch: ImportOut
    warnings: list[str]
    dry_run: bool = False


class ReviewIn(BaseModel):
    note: str = Field(min_length=3, max_length=2000)


ExceptionStatus = Literal["open", "in_review", "resolved", "accepted", "reopened"]


class ExceptionPatch(BaseModel):
    status: ExceptionStatus
    note: str = Field(min_length=3, max_length=2000)


class ExceptionAssign(BaseModel):
    user_id: uuid.UUID | None


class AuditRunIn(BaseModel):
    period_id: uuid.UUID
    variance_threshold: Decimal = Decimal("500.00")

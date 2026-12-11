"""SQLAlchemy models. Every tenant-owned table carries organization_id for isolation."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

Money = Numeric(14, 2)
Share = Numeric(12, 8)
Area = Numeric(14, 2)


class Base(DeclarativeBase):
    pass


class Timestamps:
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class OrgOwned(Timestamps):
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)


class Organization(Timestamps, Base):
    __tablename__ = "organizations"
    name: Mapped[str] = mapped_column(String(200))
    retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)


class User(OrgOwned, Base):
    __tablename__ = "users"
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(300))
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # owner | admin | preparer | reviewer | viewer
    role: Mapped[str] = mapped_column(String(20), default="owner", server_default="owner")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    failed_login_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    mfa_secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mfa_secret_pending: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mfa_recovery_codes: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'::json"))
    mfa_last_used_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserSession(OrgOwned, Base):
    """Tracked login session. Revoking one invalidates its cookie; logout/revoke-all also bumps session_version."""

    __tablename__ = "user_sessions"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    ip_address: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(500), default="")
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserInvitation(OrgOwned, Base):
    """Single-use email invitation to join an organization with a specific role."""

    __tablename__ = "user_invitations"
    email: Mapped[str] = mapped_column(String(320), index=True)
    role: Mapped[str] = mapped_column(String(20))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PasswordResetToken(OrgOwned, Base):
    """Single-use password reset token (30 minute expiry), stored hashed at rest."""

    __tablename__ = "password_reset_tokens"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiKey(OrgOwned, Base):
    """Organization-scoped integration API key. Secret is hashed at rest and shown once."""

    __tablename__ = "api_keys"
    name: Mapped[str] = mapped_column(String(200))
    key_prefix: Mapped[str] = mapped_column(String(20), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(20), default="viewer", server_default="viewer")
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class Property(OrgOwned, Base):
    __tablename__ = "properties"
    name: Mapped[str] = mapped_column(String(200))
    property_type: Mapped[str] = mapped_column(String(50), default="retail")
    address: Mapped[str] = mapped_column(String(400), default="")
    total_rsf: Mapped[Decimal | None] = mapped_column(Area, nullable=True)
    fiscal_year_end_month: Mapped[int] = mapped_column(Integer, default=12)
    reconciliation_status: Mapped[str] = mapped_column(String(30), default="not_started")


class ReportingPeriod(OrgOwned, Base):
    __tablename__ = "reporting_periods"
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(50))
    fiscal_year_start: Mapped[date] = mapped_column(Date)
    fiscal_year_end: Mapped[date] = mapped_column(Date)
    through_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(30), default="open")


class LeaseRule(OrgOwned, Base):
    __tablename__ = "lease_rules"
    __table_args__ = (UniqueConstraint("property_id", "ref"),)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    ref: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | approved
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    admin_fee_pct: Mapped[Decimal | None] = mapped_column(Share, nullable=True)
    admin_fee_pools: Mapped[list] = mapped_column(JSON, default=list)
    admin_fee_order: Mapped[str | None] = mapped_column(String(20), nullable=True)
    unsupported_terms: Mapped[list] = mapped_column(JSON, default=list)
    source_ref: Mapped[str] = mapped_column(String(400), default="")  # e.g. "Lease p.12 s.6.2"
    notes: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AllocationRule(OrgOwned, Base):
    """One pool a lease rule participates in, with its method and adjustments."""

    __tablename__ = "allocation_rules"
    __table_args__ = (UniqueConstraint("lease_rule_id", "pool"),)
    lease_rule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lease_rules.id", ondelete="CASCADE"), index=True)
    pool: Mapped[str] = mapped_column(String(50))
    method: Mapped[str] = mapped_column(String(20))  # pro_rata | fixed_pct
    denominator_sqft: Mapped[Decimal | None] = mapped_column(Area, nullable=True)
    fixed_pct: Mapped[Decimal | None] = mapped_column(Share, nullable=True)
    excluded_categories: Mapped[list] = mapped_column(JSON, default=list)
    base_year_amount: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    gross_up_target: Mapped[Decimal | None] = mapped_column(Share, nullable=True)
    gross_up_actual: Mapped[Decimal | None] = mapped_column(Share, nullable=True)
    gross_up_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    cap_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    cap_pct: Mapped[Decimal | None] = mapped_column(Share, nullable=True)
    cap_prior_year: Mapped[Decimal | None] = mapped_column(Money, nullable=True)


class Tenant(OrgOwned, Base):
    __tablename__ = "tenants"
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    suite: Mapped[str] = mapped_column(String(50), default="")
    rentable_area: Mapped[Decimal | None] = mapped_column(Area, nullable=True)
    lease_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    lease_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    allocation_method: Mapped[str] = mapped_column(String(20), default="pro_rata")
    lease_rule_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("lease_rules.id", ondelete="SET NULL"), nullable=True
    )


class Lease(OrgOwned, Base):
    """Lease document record. Stores the original file reference, never a rewritten copy."""

    __tablename__ = "leases"
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    lease_ref: Mapped[str] = mapped_column(String(100), default="")
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("source_files.id"), nullable=True)


class ExpenseCategory(OrgOwned, Base):
    __tablename__ = "expense_categories"
    __table_args__ = (UniqueConstraint("property_id", "code"),)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(200))
    pool: Mapped[str] = mapped_column(String(50))
    controllable: Mapped[bool] = mapped_column(Boolean, default=False)
    variable: Mapped[bool] = mapped_column(Boolean, default=False)


class SourceFile(OrgOwned, Base):
    """Original uploaded bytes. Immutable. Stored in object storage (content column kept nullable for legacy backfill)."""

    __tablename__ = "source_files"
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(100))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    storage_key: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class ImportBatch(OrgOwned, Base):
    __tablename__ = "import_batches"
    __table_args__ = (UniqueConstraint("organization_id", "idempotency_key", name="uq_import_batches_org_idem"),)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # gl | billings
    status: Mapped[str] = mapped_column(String(20), default="uploaded")  # uploaded | committed | failed
    parser_version: Mapped[str] = mapped_column(String(20), default="1", server_default="1")
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_file_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source_files.id"))
    column_map: Mapped[dict] = mapped_column(JSON, default=dict)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    accepted_count: Mapped[int] = mapped_column(Integer, default=0)
    rejected_rows: Mapped[list] = mapped_column(JSON, default=list)  # [{row, errors, values}]
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class GLTransaction(OrgOwned, Base):
    __tablename__ = "gl_transactions"
    __table_args__ = (Index("ix_gl_transactions_property_account_date", "property_id", "gl_account", "txn_date"),)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    import_batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_batches.id", ondelete="CASCADE"), index=True)
    source_row: Mapped[int] = mapped_column(Integer)
    gl_account: Mapped[str] = mapped_column(String(50), index=True)
    account_name: Mapped[str] = mapped_column(String(200), default="")
    txn_date: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Money)
    vendor: Mapped[str] = mapped_column(String(200), default="")
    description: Mapped[str] = mapped_column(String(500), default="")
    excluded_by_review: Mapped[bool] = mapped_column(Boolean, default=False)


class ExpenseMapping(OrgOwned, Base):
    __tablename__ = "expense_mappings"
    __table_args__ = (UniqueConstraint("property_id", "gl_account"),)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    gl_account: Mapped[str] = mapped_column(String(50))
    category_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="needs_review")
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    explanation: Mapped[str] = mapped_column(Text, default="")
    source_ref: Mapped[str] = mapped_column(String(400), default="")


class CamBilling(OrgOwned, Base):
    __tablename__ = "cam_billings"
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    import_batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_batches.id", ondelete="CASCADE"))
    source_row: Mapped[int] = mapped_column(Integer)
    bill_date: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Money)
    description: Mapped[str] = mapped_column(String(300), default="")


class AuditRun(OrgOwned, Base):
    __tablename__ = "audit_runs"
    __table_args__ = (
        UniqueConstraint("organization_id", "idempotency_key", name="uq_audit_runs_org_idem"),
        Index("ix_audit_runs_property_created", "property_id", "created_at"),
    )
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    period_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reporting_periods.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20), default="completed")
    provisional: Mapped[bool] = mapped_column(Boolean, default=True)
    input_hash: Mapped[str] = mapped_column(String(64))
    engine_version: Mapped[str] = mapped_column(String(20), default="0.1.0", server_default="0.1.0")
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # immutable normalized inputs
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class AuditResult(OrgOwned, Base):
    __tablename__ = "audit_results"
    audit_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("audit_runs.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(20))
    total: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    admin_fee: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    billed: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    variance: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    lines: Mapped[list] = mapped_column(JSON, default=list)
    unresolved_reasons: Mapped[list] = mapped_column(JSON, default=list)


class CalculationTrace(OrgOwned, Base):
    __tablename__ = "calculation_traces"
    audit_result_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("audit_results.id", ondelete="CASCADE"), index=True)
    steps: Mapped[list] = mapped_column(JSON, default=list)


class AuditExceptionRow(OrgOwned, Base):
    __tablename__ = "exceptions"
    audit_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("audit_runs.id", ondelete="CASCADE"), index=True)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(50))
    severity: Mapped[str] = mapped_column(String(10))
    message: Mapped[str] = mapped_column(Text)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=True)
    gl_account: Mapped[str | None] = mapped_column(String(50), nullable=True)
    pool: Mapped[str | None] = mapped_column(String(50), nullable=True)
    transaction_ids: Mapped[list] = mapped_column(JSON, default=list)
    amount: Mapped[Decimal | None] = mapped_column(Money, nullable=True)
    # open | in_review | resolved | accepted | reopened
    status: Mapped[str] = mapped_column(String(20), default="open")
    resolution_note: Mapped[str] = mapped_column(Text, default="")
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class ReviewDecision(OrgOwned, Base):
    __tablename__ = "review_decisions"
    __table_args__ = (Index("ix_review_decisions_target", "target_type", "target_id"),)
    property_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("properties.id", ondelete="CASCADE"), index=True)
    target_type: Mapped[str] = mapped_column(String(50))  # expense_mapping | lease_rule | exception | gl_transaction
    target_id: Mapped[str] = mapped_column(String(100))
    decision: Mapped[str] = mapped_column(String(50))
    note: Mapped[str] = mapped_column(Text, default="")
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class AuditLog(OrgOwned, Base):
    """Append-only change log."""

    __tablename__ = "audit_log"
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(50))
    entity_type: Mapped[str] = mapped_column(String(50))
    entity_id: Mapped[str] = mapped_column(String(100))
    before: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSON, nullable=True)


# --- Workflows -------------------------------------------------------------------------------
# A workflow is a named, versioned graph of nodes. Every save creates an immutable version;
# runs always reference the exact version they executed. See docs/WORKFLOWS.md.


class Workflow(OrgOwned, Base):
    __tablename__ = "workflows"
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(50), default="custom")
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | active | archived
    template_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workflow_versions.id", use_alter=True, name="fk_workflows_current_version"), nullable=True
    )
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class WorkflowVersion(OrgOwned, Base):
    """Immutable definition. Nodes and edges are also stored row by row for querying."""

    __tablename__ = "workflow_versions"
    __table_args__ = (UniqueConstraint("workflow_id", "number"),)
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    definition: Mapped[dict] = mapped_column(JSON, default=dict)  # {"nodes": [...], "edges": [...]}
    definition_hash: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class WorkflowNode(OrgOwned, Base):
    __tablename__ = "workflow_nodes"
    __table_args__ = (UniqueConstraint("version_id", "node_key"),)
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_versions.id", ondelete="CASCADE"), index=True)
    node_key: Mapped[str] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(50))
    label: Mapped[str] = mapped_column(String(200), default="")
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    position: Mapped[dict] = mapped_column(JSON, default=dict)


class WorkflowEdge(OrgOwned, Base):
    __tablename__ = "workflow_edges"
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_versions.id", ondelete="CASCADE"), index=True)
    edge_key: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64))
    source_port: Mapped[str] = mapped_column(String(50), default="out")
    target: Mapped[str] = mapped_column(String(64))
    target_port: Mapped[str] = mapped_column(String(50), default="in")


class WorkflowRun(OrgOwned, Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        UniqueConstraint("organization_id", "idempotency_key", name="uq_workflow_runs_org_idem"),
        Index("ix_workflow_runs_workflow_created", "workflow_id", "created_at"),
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_versions.id"))
    # queued | running | waiting_approval | completed | failed | cancelled | rejected
    status: Mapped[str] = mapped_column(String(20), default="queued")
    inputs: Mapped[dict] = mapped_column(JSON, default=dict)  # node_key -> source_file id
    retry_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflow_runs.id"), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class WorkflowStepRun(OrgOwned, Base):
    __tablename__ = "workflow_step_runs"
    __table_args__ = (UniqueConstraint("run_id", "node_key"),)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), index=True)
    node_key: Mapped[str] = mapped_column(String(64))
    node_type: Mapped[str] = mapped_column(String(50))
    label: Mapped[str] = mapped_column(String(200), default="")
    position: Mapped[int] = mapped_column(Integer, default=0)  # execution order
    # pending | running | completed | failed | skipped | waiting_approval | cancelled
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    logs: Mapped[list] = mapped_column(JSON, default=list)
    outputs: Mapped[dict] = mapped_column(JSON, default=dict)  # port -> {columns, rows (preview), row_count}
    issues: Mapped[list] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(Text, default="")


class WorkflowArtifact(OrgOwned, Base):
    """Files a run produced. kind: output (downloadable) or step_data (internal, for resume)."""

    __tablename__ = "workflow_artifacts"
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), index=True)
    step_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workflow_step_runs.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(20), default="output")
    name: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str | None] = mapped_column(String(500), nullable=True, index=True)
    content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkflowApproval(OrgOwned, Base):
    __tablename__ = "workflow_approvals"
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"), index=True)
    step_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workflow_step_runs.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | approved | rejected
    instructions: Mapped[str] = mapped_column(Text, default="")
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")


class WorkflowTemplate(Timestamps, Base):
    """Built-in templates, shared by every organization. Synced from app/workflows/templates.py."""

    __tablename__ = "workflow_templates"
    key: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(50))
    version: Mapped[int] = mapped_column(Integer, default=1)
    definition: Mapped[dict] = mapped_column(JSON, default=dict)


class BackgroundJob(OrgOwned, Base):
    """Postgres-backed durable job queue claimed with SELECT ... FOR UPDATE SKIP LOCKED."""

    __tablename__ = "background_jobs"
    __table_args__ = (
        UniqueConstraint("organization_id", "idempotency_key", name="uq_background_jobs_org_idem"),
        Index("ix_background_jobs_queue", "status", "next_run_at", "created_at"),
        Index("ix_background_jobs_lease", "status", "lease_expires_at"),
    )
    # workflow_run | import_commit | report_generate | retention_purge
    job_type: Mapped[str] = mapped_column(String(50), index=True)
    # queued | running | completed | failed | dead_letter
    status: Mapped[str] = mapped_column(String(20), default="queued", server_default="queued")
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'::json"))
    result: Mapped[dict] = mapped_column(JSON, default=dict, server_default=text("'{}'::json"))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dead_lettered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), nullable=True)

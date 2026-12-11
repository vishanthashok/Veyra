import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .. import models as M
from ..auth import (
    COOKIE,
    MFA_REQUIRED_ROLES,
    Actor,
    consume_recovery_code,
    create_user_session,
    current_actor,
    make_mfa_challenge_token,
    require_preparer,
    require_read,
    verify_password,
    verify_totp,
)
from ..config import settings
from ..core import ratelimit as rl
from ..db import get_session
from ..schemas import (
    CategoryIn,
    CategoryOut,
    LoginIn,
    MeOut,
    PeriodIn,
    PeriodOut,
    PropertyIn,
    PropertyOut,
    TenantIn,
    TenantOut,
)
from ..scoping import OPEN_STATUSES, get_owned, log, scoped, snapshot

router = APIRouter()


@router.post("/auth/login", response_model=MeOut)
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_session)):
    email = body.email.lower().strip()
    ip = request.client.host if request.client else "unknown"
    wait = max(rl.failed_logins_by_email.blocked(email), rl.failed_logins_by_ip.blocked(ip))
    if wait:
        raise HTTPException(
            429, "Too many failed sign-in attempts. Try again later.", headers={"Retry-After": str(wait)}
        )
    now = datetime.now(UTC)
    user = db.scalar(select(M.User).where(M.User.email == email).with_for_update())
    if user is not None and user.locked_until is not None:
        if user.locked_until > now:
            lock_wait = max(1, int((user.locked_until - now).total_seconds()))
            raise HTTPException(
                429,
                "Account is temporarily locked due to too many failed sign-in attempts. Try again later.",
                headers={"Retry-After": str(lock_wait)},
            )
        # Lockout expired: reset stale failure counter so a single typo does not immediately re-lock.
        user.failed_login_attempts = 0
        user.locked_until = None

    def _record_failed_attempt() -> None:
        rl.failed_logins_by_email.hit(email)
        rl.failed_logins_by_ip.hit(ip)
        if user is not None and user.is_active:
            user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
            if user.failed_login_attempts >= settings.account_lockout_attempts:
                user.locked_until = now + timedelta(minutes=settings.account_lockout_minutes)
                lock_actor = Actor(user.id, user.organization_id, user.email, user.name, user.role)
                log(db, lock_actor, "account_locked", user, after={"attempts": user.failed_login_attempts})
            db.commit()

    if user is None or not user.is_active or not verify_password(user.password_hash, body.password):
        _record_failed_attempt()
        raise HTTPException(401, "Invalid email or password")

    if user.mfa_enabled:
        if body.totp_code:
            step = (
                verify_totp(user.mfa_secret, body.totp_code, last_used_step=user.mfa_last_used_step)
                if user.mfa_secret
                else None
            )
            if step is None:
                _record_failed_attempt()
                raise HTTPException(401, "Invalid or already-used MFA code.")
            user.mfa_last_used_step = step
        elif body.recovery_code:
            matched, remaining = consume_recovery_code(list(user.mfa_recovery_codes or []), body.recovery_code)
            if not matched:
                _record_failed_attempt()
                raise HTTPException(401, "Invalid recovery code.")
            user.mfa_recovery_codes = remaining
        else:
            db.commit()
            raise HTTPException(
                401,
                {"mfa_required": True, "mfa_token": make_mfa_challenge_token(user)},
                headers={"X-MFA-Required": "true"},
            )

    rl.failed_logins_by_email.reset(email)
    user.failed_login_attempts = 0
    user.locked_until = None
    user.last_login_at = now
    _, token = create_user_session(db, user, request)
    db.commit()
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_max_age_seconds,
    )
    return MeOut(
        user_id=user.id,
        org_id=user.organization_id,
        email=user.email,
        name=user.name,
        role=user.role,
        mfa_enabled=user.mfa_enabled,
        mfa_required=user.role in MFA_REQUIRED_ROLES,
    )


@router.post("/auth/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_session)):
    """Revokes every session for the user by bumping session_version (F-07)."""
    try:
        actor = current_actor(request, db)
    except HTTPException:
        actor = None
    if actor and actor.user_id is not None:
        user = db.get(M.User, actor.user_id)
        if user is not None:
            now = datetime.now(UTC)
            db.execute(
                update(M.UserSession)
                .where(M.UserSession.user_id == user.id, M.UserSession.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            user.session_version += 1
            db.commit()
    response.delete_cookie(COOKIE)


@router.get("/auth/me", response_model=MeOut)
def me(actor: Actor = Depends(current_actor)):
    return MeOut(
        user_id=actor.user_id,
        org_id=actor.org_id,
        email=actor.email,
        name=actor.name,
        role=actor.role,
        mfa_enabled=actor.mfa_enabled,
        mfa_required=actor.role in MFA_REQUIRED_ROLES,
    )


# Properties ------------------------------------------------------------------

PROP_FIELDS = list(PropertyIn.model_fields)


@router.get("/properties", response_model=list[PropertyOut])
def list_properties(actor: Actor = Depends(require_read), db: Session = Depends(get_session)):
    return db.scalars(scoped(M.Property, actor).order_by(M.Property.name)).all()


@router.post("/properties", response_model=PropertyOut, status_code=201)
def create_property(body: PropertyIn, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)):
    p = M.Property(organization_id=actor.org_id, **body.model_dump())
    db.add(p)
    db.flush()
    log(db, actor, "create", p, after=snapshot(p, PROP_FIELDS))
    db.commit()
    return p


@router.get("/properties/{pid}", response_model=PropertyOut)
def get_property(pid: uuid.UUID, actor: Actor = Depends(require_read), db: Session = Depends(get_session)):
    return get_owned(db, M.Property, pid, actor)


@router.put("/properties/{pid}", response_model=PropertyOut)
def update_property(
    pid: uuid.UUID, body: PropertyIn, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)
):
    p = get_owned(db, M.Property, pid, actor)
    before = snapshot(p, PROP_FIELDS)
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    log(db, actor, "update", p, before, snapshot(p, PROP_FIELDS))
    db.commit()
    return p


# Periods ---------------------------------------------------------------------


@router.get("/properties/{pid}/periods", response_model=list[PeriodOut])
def list_periods(pid: uuid.UUID, actor: Actor = Depends(require_read), db: Session = Depends(get_session)):
    get_owned(db, M.Property, pid, actor)
    return db.scalars(
        scoped(M.ReportingPeriod, actor)
        .where(M.ReportingPeriod.property_id == pid)
        .order_by(M.ReportingPeriod.fiscal_year_start.desc())
    ).all()


@router.post("/properties/{pid}/periods", response_model=PeriodOut, status_code=201)
def create_period(
    pid: uuid.UUID, body: PeriodIn, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)
):
    get_owned(db, M.Property, pid, actor)
    if not (body.fiscal_year_start <= body.through_date <= body.fiscal_year_end):
        raise HTTPException(422, "Through date must fall inside the fiscal year.")
    per = M.ReportingPeriod(organization_id=actor.org_id, property_id=pid, **body.model_dump())
    db.add(per)
    db.flush()
    log(db, actor, "create", per, after=snapshot(per, list(PeriodIn.model_fields)))
    db.commit()
    return per


# Tenants ---------------------------------------------------------------------

TENANT_FIELDS = list(TenantIn.model_fields)


def _check_rule(db, actor, pid, rule_id):
    if rule_id is not None:
        r = get_owned(db, M.LeaseRule, rule_id, actor)
        if r.property_id != pid:
            raise HTTPException(422, "Lease rule belongs to another property.")


@router.get("/properties/{pid}/tenants", response_model=list[TenantOut])
def list_tenants(pid: uuid.UUID, actor: Actor = Depends(require_read), db: Session = Depends(get_session)):
    get_owned(db, M.Property, pid, actor)
    return db.scalars(
        scoped(M.Tenant, actor).where(M.Tenant.property_id == pid).order_by(M.Tenant.suite, M.Tenant.name)
    ).all()


@router.post("/properties/{pid}/tenants", response_model=TenantOut, status_code=201)
def create_tenant(
    pid: uuid.UUID, body: TenantIn, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)
):
    get_owned(db, M.Property, pid, actor)
    _check_rule(db, actor, pid, body.lease_rule_id)
    t = M.Tenant(organization_id=actor.org_id, property_id=pid, **body.model_dump())
    db.add(t)
    db.flush()
    log(db, actor, "create", t, after=snapshot(t, TENANT_FIELDS))
    db.commit()
    return t


@router.put("/tenants/{tid}", response_model=TenantOut)
def update_tenant(
    tid: uuid.UUID, body: TenantIn, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)
):
    t = get_owned(db, M.Tenant, tid, actor)
    _check_rule(db, actor, t.property_id, body.lease_rule_id)
    before = snapshot(t, TENANT_FIELDS)
    for k, v in body.model_dump().items():
        setattr(t, k, v)
    log(db, actor, "update", t, before, snapshot(t, TENANT_FIELDS))
    db.commit()
    return t


@router.delete("/tenants/{tid}", status_code=204)
def delete_tenant(tid: uuid.UUID, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)):
    """Only tenants with no billings and no audit history can be deleted (F-02)."""
    t = get_owned(db, M.Tenant, tid, actor)
    billings = db.scalar(select(func.count()).select_from(M.CamBilling).where(M.CamBilling.tenant_id == t.id))
    results = db.scalar(select(func.count()).select_from(M.AuditResult).where(M.AuditResult.tenant_id == t.id))
    if billings or results:
        raise HTTPException(
            409,
            f"{t.name} has {billings} billing records and {results} audit results. "
            "Tenants with financial history cannot be deleted.",
        )
    log(db, actor, "delete", t, before=snapshot(t, TENANT_FIELDS))
    db.delete(t)
    db.commit()


# Categories ------------------------------------------------------------------


@router.get("/properties/{pid}/categories", response_model=list[CategoryOut])
def list_categories(pid: uuid.UUID, actor: Actor = Depends(require_read), db: Session = Depends(get_session)):
    get_owned(db, M.Property, pid, actor)
    return db.scalars(
        scoped(M.ExpenseCategory, actor)
        .where(M.ExpenseCategory.property_id == pid)
        .order_by(M.ExpenseCategory.pool, M.ExpenseCategory.code)
    ).all()


@router.post("/properties/{pid}/categories", response_model=CategoryOut, status_code=201)
def create_category(
    pid: uuid.UUID, body: CategoryIn, actor: Actor = Depends(require_preparer), db: Session = Depends(get_session)
):
    get_owned(db, M.Property, pid, actor)
    exists = db.scalar(
        scoped(M.ExpenseCategory, actor).where(
            M.ExpenseCategory.property_id == pid, M.ExpenseCategory.code == body.code
        )
    )
    if exists:
        raise HTTPException(409, f"Category {body.code} already exists.")
    c = M.ExpenseCategory(organization_id=actor.org_id, property_id=pid, **body.model_dump())
    db.add(c)
    db.flush()
    log(db, actor, "create", c, after=body.model_dump())
    db.commit()
    return c


# Dashboard -------------------------------------------------------------------


def _severity_order(x: dict) -> tuple[int, str]:
    return (["error", "warning", "info"].index(x["severity"]), x["type"])


@router.get("/dashboard")
def dashboard(actor: Actor = Depends(require_read), db: Session = Depends(get_session)):
    """Readiness per property with a fixed number of grouped queries (F-14)."""
    org = actor.org_id
    props = db.scalars(scoped(M.Property, actor).order_by(M.Property.name)).all()

    def grouped(stmt):
        return {k: v for k, v in db.execute(stmt).all()}  # noqa: C416

    tenants = grouped(
        select(M.Tenant.property_id, func.count()).where(M.Tenant.organization_id == org).group_by(M.Tenant.property_id)
    )
    no_area = grouped(
        select(M.Tenant.property_id, func.count())
        .where(M.Tenant.organization_id == org, M.Tenant.rentable_area.is_(None))
        .group_by(M.Tenant.property_id)
    )
    rule_status = {r.id: r.status for r in db.scalars(scoped(M.LeaseRule, actor))}
    no_rule: dict = {}
    draft_rule: dict = {}
    for pid, rid in db.execute(
        select(M.Tenant.property_id, M.Tenant.lease_rule_id).where(M.Tenant.organization_id == org)
    ):
        if rid is None:
            no_rule[pid] = no_rule.get(pid, 0) + 1
        elif rule_status.get(rid) != "approved":
            draft_rule[pid] = draft_rule.get(pid, 0) + 1
    unapproved_rules = grouped(
        select(M.LeaseRule.property_id, func.count())
        .where(M.LeaseRule.organization_id == org, M.LeaseRule.status != "approved")
        .group_by(M.LeaseRule.property_id)
    )
    accounts = grouped(
        select(M.GLTransaction.property_id, func.count(func.distinct(M.GLTransaction.gl_account)))
        .where(M.GLTransaction.organization_id == org)
        .group_by(M.GLTransaction.property_id)
    )
    reviewed = grouped(
        select(M.ExpenseMapping.property_id, func.count())
        .where(
            M.ExpenseMapping.organization_id == org,
            M.ExpenseMapping.status != "needs_review",
            M.ExpenseMapping.gl_account.in_(
                select(M.GLTransaction.gl_account).where(M.GLTransaction.property_id == M.ExpenseMapping.property_id)
            ),
        )
        .group_by(M.ExpenseMapping.property_id)
    )
    gl_rows = grouped(
        select(M.GLTransaction.property_id, func.count())
        .where(M.GLTransaction.organization_id == org)
        .group_by(M.GLTransaction.property_id)
    )
    bill_rows = grouped(
        select(M.CamBilling.property_id, func.count())
        .where(M.CamBilling.organization_id == org)
        .group_by(M.CamBilling.property_id)
    )
    latest_ids = (
        select(M.AuditRun.property_id, func.max(M.AuditRun.created_at).label("mx"))
        .where(M.AuditRun.organization_id == org)
        .group_by(M.AuditRun.property_id)
        .subquery()
    )
    latest = {
        r.property_id: r
        for r in db.scalars(
            select(M.AuditRun).join(
                latest_ids,
                (M.AuditRun.property_id == latest_ids.c.property_id) & (M.AuditRun.created_at == latest_ids.c.mx),
            )
        )
    }
    open_exc: dict = {}
    if latest:
        for pid, sev, n in db.execute(
            select(M.AuditExceptionRow.property_id, M.AuditExceptionRow.severity, func.count())
            .where(
                M.AuditExceptionRow.audit_run_id.in_([r.id for r in latest.values()]),
                M.AuditExceptionRow.status.in_(OPEN_STATUSES),
            )
            .group_by(M.AuditExceptionRow.property_id, M.AuditExceptionRow.severity)
        ):
            open_exc.setdefault(pid, {})[sev] = n
    open_types: dict = {}
    if latest:
        for pid, typ, sev, n in db.execute(
            select(
                M.AuditExceptionRow.property_id,
                M.AuditExceptionRow.type,
                M.AuditExceptionRow.severity,
                func.count(),
            )
            .where(
                M.AuditExceptionRow.audit_run_id.in_([r.id for r in latest.values()]),
                M.AuditExceptionRow.status.in_(OPEN_STATUSES),
            )
            .group_by(M.AuditExceptionRow.property_id, M.AuditExceptionRow.type, M.AuditExceptionRow.severity)
        ):
            open_types.setdefault(pid, []).append({"type": typ, "severity": sev, "count": n})
    periods: dict = {}
    for per in db.scalars(
        scoped(M.ReportingPeriod, actor).order_by(
            M.ReportingPeriod.fiscal_year_start.desc(), M.ReportingPeriod.through_date.desc()
        )
    ):
        periods.setdefault(per.property_id, per)

    out = []
    for p in props:
        n_acc = accounts.get(p.id, 0)
        needs_review = n_acc - reviewed.get(p.id, 0)
        checks = {
            "gl_imported": gl_rows.get(p.id, 0) > 0,
            "billings_imported": bill_rows.get(p.id, 0) > 0,
            "accounts_reviewed": n_acc > 0 and needs_review == 0,
            "tenants_have_area": tenants.get(p.id, 0) > 0 and no_area.get(p.id, 0) == 0,
            "tenants_have_approved_rules": tenants.get(p.id, 0) > 0
            and no_rule.get(p.id, 0) + draft_rule.get(p.id, 0) == 0,
            "audit_run": p.id in latest,
            "no_open_errors": p.id in latest and open_exc.get(p.id, {}).get("error", 0) == 0,
        }
        run = latest.get(p.id)
        out.append(
            {
                "id": str(p.id),
                "name": p.name,
                "property_type": p.property_type,
                "reconciliation_status": p.reconciliation_status,
                "tenants": tenants.get(p.id, 0),
                "gl_accounts": n_acc,
                "accounts_needing_review": needs_review,
                "tenants_missing_rules": no_rule.get(p.id, 0),
                "tenants_with_draft_rules": draft_rule.get(p.id, 0),
                "unapproved_rules": unapproved_rules.get(p.id, 0),
                "tenants_missing_area": no_area.get(p.id, 0),
                "open_exceptions": open_exc.get(p.id, {}),
                "open_exception_types": sorted(open_types.get(p.id, []), key=_severity_order),
                "period": (
                    {
                        "id": str(periods[p.id].id),
                        "label": periods[p.id].label,
                        "fiscal_year_start": str(periods[p.id].fiscal_year_start),
                        "fiscal_year_end": str(periods[p.id].fiscal_year_end),
                        "through_date": str(periods[p.id].through_date),
                    }
                    if p.id in periods
                    else None
                ),
                "checks": checks,
                "completeness": round(100 * sum(checks.values()) / len(checks)),
                "ready": all(checks.values()),
                "latest_audit": {
                    "id": str(run.id),
                    "created_at": run.created_at.isoformat(),
                    "engine_version": run.engine_version,
                    "through_date": (run.summary.get("period") or {}).get("through_date"),
                    "tenants_calculated": run.summary.get("tenants_calculated"),
                    "tenants_unresolved": run.summary.get("tenants_unresolved"),
                }
                if run
                else None,
            }
        )
    return {"properties": out}


# Activity ----------------------------------------------------------------------

_DECISION_TEXT = {
    "expense_mapping": "classified GL {target}",
    "lease_rule": "{decision} lease rule",
    "exception": "marked an exception {decision}",
    "gl_transaction": "{decision}d a GL transaction",
}


@router.get("/activity")
def activity(
    limit: int = 30,
    property_id: uuid.UUID | None = None,
    actor: Actor = Depends(require_read),
    db: Session = Depends(get_session),
):
    """Recent events built only from stored records: audit runs, committed imports and reviewer
    decisions. Nothing is synthesized."""
    limit = max(1, min(limit, 100))
    props = {p.id: p.name for p in db.scalars(scoped(M.Property, actor))}
    users = {u.id: u.name for u in db.scalars(scoped(M.User, actor))}
    rules = {str(r.id): r.ref for r in db.scalars(scoped(M.LeaseRule, actor))}

    def scope(q, model):
        return q.where(model.property_id == property_id) if property_id else q

    events = []
    for r in db.scalars(
        scope(scoped(M.AuditRun, actor), M.AuditRun).order_by(M.AuditRun.created_at.desc()).limit(limit)
    ):
        s = r.summary or {}
        events.append(
            {
                "kind": "audit_run",
                "at": r.created_at.isoformat(),
                "actor": users.get(r.created_by),
                "property_id": str(r.property_id),
                "property": props.get(r.property_id),
                "title": "ran an audit",
                "detail": f"{s.get('tenants_calculated', 0)} calculated, {s.get('tenants_unresolved', 0)} unresolved",
                "ref": str(r.id),
            }
        )
    for b in db.scalars(
        scope(scoped(M.ImportBatch, actor), M.ImportBatch)
        .where(M.ImportBatch.status.in_(["committed", "failed"]))
        .order_by(M.ImportBatch.updated_at.desc())
        .limit(limit)
    ):
        kind = {"gl": "general ledger", "billings": "billings", "lease_rules": "lease rules"}.get(b.kind, b.kind)
        events.append(
            {
                "kind": "import" if b.status == "committed" else "import_failed",
                "at": b.updated_at.isoformat(),
                "actor": users.get(b.created_by),
                "property_id": str(b.property_id),
                "property": props.get(b.property_id),
                "title": f"imported {kind}" if b.status == "committed" else f"{kind} import failed",
                "detail": f"{b.accepted_count} rows, {len(b.rejected_rows or [])} rejected"
                if b.status == "committed"
                else "Nothing was written",
                "ref": str(b.id),
            }
        )
    for d in db.scalars(
        scope(scoped(M.ReviewDecision, actor), M.ReviewDecision)
        .where(M.ReviewDecision.decision != "assigned")
        .order_by(M.ReviewDecision.created_at.desc())
        .limit(limit)
    ):
        target = rules.get(d.target_id, d.target_id) if d.target_type == "lease_rule" else d.target_id
        title = _DECISION_TEXT.get(d.target_type, "{decision}").format(
            decision=d.decision.replace("_", " "), target=target
        )
        if d.target_type == "lease_rule":
            title = f"{'approved' if d.decision == 'approve' else 'returned to draft'} lease rule {target}"
        events.append(
            {
                "kind": d.target_type,
                "at": d.created_at.isoformat(),
                "actor": users.get(d.reviewer_id),
                "property_id": str(d.property_id),
                "property": props.get(d.property_id),
                "title": title,
                "detail": d.note,
                "ref": d.target_id,
                "decision": d.decision,
            }
        )
    events.sort(key=lambda e: e["at"], reverse=True)
    return events[:limit]

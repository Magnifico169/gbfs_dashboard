"""Административные страницы. Все действия выполняются с проверенной ролью администратора."""

from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.auth import require_admin
from app.api.deps import get_session
from app.models import IngestRun, StationQuarantine, System, SystemSetting
from app.models.auth import AuditLog, UserAccount, UserScope, Zone
from app.repositories.accounts import AccountRepository, audit
from app.repositories.dashboard import DashboardRepository
from app.schemas.auth import RoleName, UserCreate, Username, UserUpdate
from app.services.auth import Principal
from app.web.routes import User, templates

router = APIRouter(prefix="/ui/admin", include_in_schema=False)
PAGE = 50
Cursor = Annotated[int | None, Query(gt=0)]
PageNumber = Annotated[int, Query(alias="page", ge=1)]
PositiveId = Annotated[int, Form(gt=0)]
SystemId = Annotated[str, Form(min_length=1, max_length=200)]


def admin_user(request: Request, principal: User):
    admin = require_admin(user=principal)
    request.state.admin = admin
    return admin


def accounts(
    admin: Annotated[Principal, Depends(admin_user)],
    session: Annotated[Session, Depends(get_session, scope="function")],
):
    admin.access.apply(session=session)
    return AccountRepository(session=session, actor=int(admin.sub))


AdminAccounts = Annotated[AccountRepository, Depends(accounts)]


def list_fragment(request):
    return (
        request.headers.get("HX-Target") == "admin-list"
        and request.headers.get("HX-Request") == "true"
        and not request.headers.get("HX-History-Restore-Request")
    )


def page(request, section, **values):
    return templates.TemplateResponse(
        request=request,
        name="admin_list.html"
        if "page_count" in values and list_fragment(request=request)
        else "admin.html",
        context={
            "user": request.state.admin,
            "section": section,
            **values,
        },
    )


def recent(session, query, model, before, page_number):
    if before is not None:
        query = query.where(model.id < before)
    total, newest = session.execute(
        query.with_only_columns(func.count(model.id), func.max(model.id))
    ).one()
    page_count = max(1, (total + PAGE - 1) // PAGE)
    current = min(page_number, page_count)
    # Keep page boundaries stable when new journal entries arrive.
    rows = (
        session.scalars(
            query.where(model.id <= newest)
            .order_by(model.id.desc())
            .offset((current - 1) * PAGE)
            .limit(PAGE)
        ).all()
        if newest is not None
        else []
    )
    return {
        "rows": rows,
        "page_number": current,
        "page_count": page_count,
        "page_before": before or (newest + 1 if newest is not None else None),
    }


@router.get("")
def ingest(
    request: Request,
    repo: AdminAccounts,
    system_id: str = "",
    errors: bool = False,
    before: Cursor = None,
    page_number: PageNumber = 1,
):
    runs = select(IngestRun)
    if system_id:
        runs = runs.where(IngestRun.system_id == system_id)
    if errors:
        runs = runs.where(IngestRun.status == "error")
    journal = recent(
        session=repo.session, query=runs, model=IngestRun, before=before, page_number=page_number
    )
    if list_fragment(request=request):
        return page(request=request, section="ingest", **journal)

    window = datetime.now(UTC) - timedelta(days=1)
    summary = (
        select(
            IngestRun.feed,
            func.count().label("total"),
            func.count().filter(IngestRun.status == "error").label("failures"),
            func.max(IngestRun.finished_at).filter(IngestRun.status != "error").label("last_ok"),
        )
        .where(IngestRun.started_at >= window)
        .group_by(IngestRun.feed)
        .order_by(IngestRun.feed)
    )
    last_snapshot = None
    if system_id:
        last_snapshot = repo.session.scalar(
            select(IngestRun.finished_at)
            .where(
                IngestRun.system_id == system_id,
                IngestRun.feed == "station_status",
                IngestRun.status != "error",
            )
            .order_by(IngestRun.started_at.desc())
            .limit(1)
        )
        summary = summary.where(IngestRun.system_id == system_id)
    return page(
        request=request,
        section="ingest",
        system_id=system_id,
        errors=errors,
        last_snapshot=last_snapshot,
        summary=repo.session.execute(summary).all(),
        now=datetime.now(UTC),
        **journal,
    )


@router.get("/quarantine")
def quarantine(
    request: Request,
    repo: AdminAccounts,
    system_id: str = "",
    before: Cursor = None,
    page_number: PageNumber = 1,
):
    query = select(StationQuarantine)
    if system_id:
        query = query.where(StationQuarantine.system_id == system_id)
    return page(
        request=request,
        section="quarantine",
        system_id=system_id,
        **recent(
            session=repo.session,
            query=query,
            model=StationQuarantine,
            before=before,
            page_number=page_number,
        ),
    )


@router.get("/systems")
def systems(request: Request, repo: AdminAccounts, q: str = "", after: str = ""):
    query = (
        select(SystemSetting, System.name)
        .outerjoin(System, System.id == SystemSetting.system_id)
        .where(SystemSetting.system_id > after)
    )
    if q:
        query = query.where(
            or_(
                SystemSetting.system_id.icontains(q, autoescape=True),
                System.name.icontains(q, autoescape=True),
                SystemSetting.location.icontains(q, autoescape=True),
                SystemSetting.country_code.icontains(q, autoescape=True),
            )
        )
    rows = repo.session.execute(query.order_by(SystemSetting.system_id).limit(PAGE + 1)).all()
    return page(
        request=request,
        section="systems",
        rows=rows[:PAGE],
        q=q,
        next_system=rows[PAGE - 1][0].system_id if len(rows) > PAGE else None,
    )


@router.post("/systems")
def configure_system(
    repo: AdminAccounts,
    system_id: SystemId,
    poll_interval_s: Annotated[str, Form()] = "",
    enabled: Annotated[bool, Form()] = False,
):
    setting = repo.session.get(SystemSetting, system_id)
    if setting is None:
        raise HTTPException(404, "system_not_found")
    setting.enabled = enabled
    if enabled:
        interval = None
        if poll_interval_s:
            try:
                interval = int(poll_interval_s)
            except ValueError:
                raise HTTPException(422, "Интервал должен быть целым числом секунд") from None
            if not 1 <= interval <= 2147483647:
                raise HTTPException(422, "Интервал вне допустимого диапазона")
        setting.poll_interval_s = interval
    audit(session=repo.session, actor=repo.actor, action="system.update", target=system_id)
    return RedirectResponse(url="/ui/admin/systems?" + urlencode({"q": system_id}), status_code=303)


@router.get("/systems/info")
def system_info(request: Request, repo: AdminAccounts, system_id: str):
    setting = repo.session.get(SystemSetting, system_id)
    system = repo.session.get(System, system_id)
    if setting is None and system is None:
        raise HTTPException(404, "system_not_found")
    return page(
        request=request, section="system", system_id=system_id, setting=setting, record=system
    )


@router.get("/users")
def users(
    request: Request, repo: AdminAccounts, before: Cursor = None, page_number: PageNumber = 1
):
    return page(
        request=request,
        section="users",
        **recent(
            session=repo.session,
            query=select(UserAccount),
            model=UserAccount,
            before=before,
            page_number=page_number,
        ),
    )


@router.post("/users")
def create_user(
    repo: AdminAccounts,
    username: Annotated[Username, Form()],
    password: Annotated[str, Form(min_length=12, max_length=1024)],
    role: Annotated[RoleName, Form()],
):
    row = repo.create_user(body=UserCreate(username=username, password=password, role=role))
    return RedirectResponse(url=f"/ui/admin/users/{row['id']}", status_code=303)


@router.get("/users/{user_id}")
def account(request: Request, repo: AdminAccounts, user_id: int, system_id: str = ""):
    user = repo.user(user_id=user_id)
    scopes = repo.session.execute(
        select(UserScope.system_id, Zone.name)
        .join(Zone, Zone.id == UserScope.zone_id)
        .where(UserScope.user_id == user_id)
        .order_by(UserScope.system_id)
    ).all()
    return page(
        request=request,
        section="account",
        account=user,
        scopes=scopes,
        **zone_options(repo=repo, system_id=system_id),
    )


@router.post("/users/{user_id}")
def update_user(
    repo: AdminAccounts,
    user_id: int,
    role: Annotated[RoleName, Form()],
    password: Annotated[str, Form(max_length=1024)] = "",
    active: Annotated[bool, Form()] = False,
):
    if password and len(password) < 12:
        raise HTTPException(422, "Пароль должен содержать не менее 12 символов")
    repo.update_user(
        user_id=user_id, body=UserUpdate(role=role, active=active, password=password or None)
    )
    return RedirectResponse(url=f"/ui/admin/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/scopes")
def assign(repo: AdminAccounts, user_id: int, system_id: SystemId, zone_id: PositiveId):
    repo.put_scope(user_id=user_id, system_id=system_id, zone_id=zone_id)
    return RedirectResponse(url=f"/ui/admin/users/{user_id}", status_code=303)


@router.post("/users/{user_id}/scopes/remove")
def remove_scope(repo: AdminAccounts, user_id: int, system_id: SystemId):
    repo.delete_scope(user_id=user_id, system_id=system_id)
    return RedirectResponse(url=f"/ui/admin/users/{user_id}", status_code=303)


def zone_options(repo, system_id):
    systems = DashboardRepository(repo.session).web_systems()
    selected = system_id or (systems[0]["id"] if systems else "")
    options = []
    if selected:
        repo.default_zone(system_id=selected)
        options = repo.session.scalars(
            select(Zone).where(Zone.system_id == selected).order_by(Zone.name)
        ).all()
    return {"systems": systems, "system_id": selected, "zones": options}


@router.get("/audit")
def audit_log(
    request: Request, repo: AdminAccounts, before: Cursor = None, page_number: PageNumber = 1
):
    return page(
        request=request,
        section="audit",
        **recent(
            session=repo.session,
            query=select(AuditLog),
            model=AuditLog,
            before=before,
            page_number=page_number,
        ),
    )

"""Jinja/HTMX-интерфейс использует тот же сервис чтения и RLS, что JSON API."""

import csv
import io
import math
from bisect import bisect_right
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.api.auth import data_access, live_access
from app.api.routes.dashboard import stream
from app.core.config.settings import get_settings
from app.core.database import get_database
from app.models import Station, StationEvent
from app.repositories.dashboard import DEMO_SYSTEM_ID, MONITORING_MAX_AGE, serialize
from app.schemas.auth import Login, Register
from app.services import auth, registration
from app.services.access import Access
from app.services.reporting import parse_calendar_period, parse_period
from app.web.board import station_count
from app.web.security import PUBLIC_DEMO_PATHS, is_browser_path

router = APIRouter(include_in_schema=False)
WEB_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=WEB_DIR / "templates")
templates.env.globals["asset_version"] = sha256(
    b"".join(
        (WEB_DIR / "static" / name).read_bytes()
        for name in ("app.css", "app.js", "chart-math.js", "search.js")
    )
).hexdigest()[:12]
ROLE_HOME = {"admin": "/ui/admin", "manager": "/ui/manager", "operator": "/ui/operator"}
templates.env.globals["role_home"] = ROLE_HOME

REPORT_PERIODS = {
    "day": "Последние сутки",
    "week": "Последняя неделя",
    "month": "Последний месяц",
    "quarter": "Последние 3 месяца",
    "half": "Последние 6 месяцев",
    "nine": "Последние 9 месяцев",
    "year": "Последний год",
    "custom": "Свои даты",
}
CATALOG_ACCESS = Access(role="admin", system_id=None, regions=None)
DEMO_ACCESS = Access(role="manager", system_id=DEMO_SYSTEM_ID, regions=None)

templates.env.filters["local_input"] = lambda value, zone: (
    datetime.fromisoformat(value)
    .astimezone(ZoneInfo(zone))
    .replace(tzinfo=None)
    .isoformat(timespec="seconds")
)
templates.env.filters["query"] = lambda value: urlencode(value)
templates.env.filters["number"] = lambda value: "—" if value is None else f"{value:,.1f}"
templates.env.filters["clock"] = lambda value, zone="UTC", fmt="%d.%m.%Y %H:%M:%S %Z": (
    datetime.fromisoformat(value).astimezone(ZoneInfo(zone)).strftime(fmt)
    if value
    else "нет данных"
)

ERRORS = {
    "username_taken": "Этот логин уже занят. Выберите другой.",
    "registration_rate_limited": "Слишком много попыток регистрации или входа. Подождите минуту.",
    "invalid_credentials": "Неверный логин или пароль, либо сеанс истёк.",
    "scope_required": (
        "Выберите систему, к станциям которой у вас есть доступ. "
        "Доступ предоставляет администратор."
    ),
    "scope_empty": (
        "У вас нет доступа к станциям этой системы. "
        "Обратитесь к администратору или войдите в другую систему."
    ),
    "system_forbidden": "Эта система недоступна вашей учётной записи.",
    "cannot_remove_own_admin_access": "Сохраните свою роль администратора и активный статус.",
    "zone_in_use": "Группа станций назначена пользователям. Сначала отзовите назначения.",
    "zone_system_or_default_immutable": (
        "Название и система для группы всех станций заданы автоматически."
    ),
    "zone_system_mismatch": "Выбранная группа станций относится к другой системе.",
    "default_zone_name_reserved": "Название зарезервировано для группы всех станций системы.",
    "unknown_region": "Выбранный регион отсутствует в справочнике этой системы.",
    "user_not_found": "Пользователь не найден.",
    "zone_not_found": "Группа станций не найдена.",
    "role_forbidden": "Этот экран недоступен для вашей роли.",
    "demo_not_ready": "Учебный набор ещё не загружен.",
    "station_not_found": "Станция не найдена среди доступных вам станций.",
    "system_not_found": "Система не найдена. Проверьте её идентификатор.",
    "no_monitoring_systems": (
        "Пока нет систем с координатами станций и обновлениями за последние 24 часа."
    ),
    "database_unavailable": "База данных временно недоступна. Повторите запрос позже.",
    "overloaded": "Сервис занят. Повторите запрос через несколько секунд.",
    "login_rate_limited": "Слишком много попыток входа. Подождите минуту.",
    "auth_not_configured": "Сервис входа не настроен. Обратитесь к администратору.",
}


def is_browser(request):
    return is_browser_path(path=request.url.path)


def error_page(request, status, code, headers=None):
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "code": code,
            "message": ERRORS.get(str(code), str(code)),
            "status": status,
            "fragment": request.headers.get("HX-Request") == "true",
            "public_demo": request.url.path in PUBLIC_DEMO_PATHS,
            "expired": status == 401
            and request.url.path.startswith("/ui/")
            and bool(request.cookies.get("gbfs_refresh")),
        },
        status_code=status,
        headers=headers,
    )


def user(request: Request):
    token = request.cookies.get("gbfs_access")
    if not token:
        raise auth.invalid_credentials()
    return auth.decode_token(token, get_settings())


User = Annotated[auth.Principal, Depends(user)]


def cookies(response, pair, request):
    secure = request.url.scheme == "https"
    response.set_cookie(
        "gbfs_access",
        pair.access_token,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
        max_age=pair.expires_in,
    )
    response.set_cookie(
        "gbfs_refresh",
        pair.refresh_token,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/ui/",
        max_age=get_settings().auth_refresh_ttl_s,
    )


def signed_in_user(request):
    if not request.cookies.get("gbfs_access"):
        return None
    try:
        return user(request=request)
    except HTTPException as error:
        if error.status_code != 401:
            raise
        return None


@router.get("/")
def home(request: Request):
    principal = signed_in_user(request=request)
    if principal:
        return RedirectResponse(url=ROLE_HOME[principal.role], status_code=303)
    return login_page(request=request)


@router.get("/wiki")
def public_wiki(request: Request):
    if signed_in_user(request=request):
        return RedirectResponse(url="/ui/wiki", status_code=303)
    return templates.TemplateResponse(request=request, name="wiki.html", context={})


@router.get("/ui/wiki")
def wiki(request: Request, principal: User):
    return templates.TemplateResponse(
        request=request, name="wiki.html", context={"user": principal}
    )


@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {})


@router.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    try:
        body = Login.model_validate(
            {
                "username": form.get("username"),
                "password": form.get("password"),
                "system_id": form.get("system_id") or None,
            }
        )
    except ValidationError:
        raise HTTPException(422, "Проверьте логин, пароль и идентификатор системы") from None

    def authenticate():
        with get_database().transaction() as session:
            return auth.login(
                session,
                body.username,
                body.password.get_secret_value(),
                body.system_id,
                get_settings(),
            )

    pair = await run_in_threadpool(authenticate)
    principal = auth.decode_token(pair.access_token, get_settings())
    destination = ROLE_HOME[principal.role]
    response = RedirectResponse(destination, 303)
    cookies(response, pair, request)
    return response


@router.post("/ui/refresh")
def refresh(request: Request):
    token = request.cookies.get("gbfs_refresh")
    if not token:
        raise auth.invalid_credentials()
    with get_database().transaction() as session:
        pair = auth.refresh(session, token, get_settings())
    response = Response(status_code=204)
    cookies(response, pair, request)
    return response


@router.post("/ui/logout")
def logout(request: Request):
    token = request.cookies.get("gbfs_refresh")
    if token:
        with get_database().transaction() as session:
            auth.logout(session, token)
    response = RedirectResponse("/login", 303)
    response.delete_cookie("gbfs_access", path="/")
    response.delete_cookie("gbfs_refresh", path="/ui/")
    return response


async def context(request, principal, system_id, role):
    if principal.role not in (role, "admin"):
        raise HTTPException(403, "role_forbidden")
    reads = request.app.state.reads
    selected = system_id or principal.system_id
    if principal.role == "manager":
        catalog = await run_in_threadpool(
            reads.query, "web_systems", None, int(principal.sub), access=CATALOG_ACCESS
        )
    else:
        access = data_access(user=principal, system_id=selected)
        catalog_id = principal.system_id if principal.role == "operator" else None
        catalog = await reads.read(
            (catalog_id or "*", "systems-ui"),
            lambda: reads.query("web_systems", catalog_id, access=CATALOG_ACCESS),
        )

    monitoring_ids = await reads.read(
        (None, "monitoring-systems"),
        lambda: reads.query("monitoring_system_ids", access=CATALOG_ACCESS),
    )
    if role == "manager":
        monitoring_ids = monitoring_ids | {DEMO_SYSTEM_ID}
    systems = [
        row for row in catalog if row["id"] in monitoring_ids and row.get("region_ids") != []
    ]
    if (
        system_id is None
        and principal.role != "operator"
        and selected not in {row["id"] for row in systems}
        and systems
    ):
        selected = systems[0]["id"]
    if selected is None:
        raise HTTPException(503, "no_monitoring_systems")
    system = next((row for row in catalog if row["id"] == selected), None)
    if principal.role == "manager":
        if system is None:
            raise HTTPException(403, "system_forbidden")
        scope = system["region_ids"]
        if scope == []:
            raise HTTPException(403, "scope_empty")
        access = Access(
            role="manager", system_id=selected, regions=tuple(scope) if scope is not None else None
        )
    elif system is None:
        raise HTTPException(404, "system_not_found")

    system_available = selected in monitoring_ids
    return {
        "user": principal,
        "system": system,
        "systems": systems,
        "system_available": system_available,
        "can_select_system": principal.role != "operator" and len(systems) > int(system_available),
        "access": access,
    }


def station_labels(rows):
    names = Counter(row["name"].strip().casefold() for row in rows)
    return {
        row["station_id"]: (
            f"{row['name'].strip() or 'Станция'} · {row['station_id']}"
            if not row["name"].strip() or names[row["name"].strip().casefold()] > 1
            else row["name"]
        )
        for row in rows
    }


def station_view(row):
    status = row.get("status") or {}
    quality = row["quality"]
    issue = {
        "invalid": "Данные недостоверны",
        "unknown": "Нет данных",
        "stale": "Потеряна связь",
    }.get(quality)
    severity = "warning" if issue else None
    badge_severity = None
    if not issue:
        if row.get("capacity_drop"):
            issue = (
                f"После полной загрузки осталось {status['bikes_available']} "
                f"из {row['capacity']} (меньше 15%)"
            )
            severity = "critical"
        elif not status.get("is_installed") or not status.get("is_renting"):
            issue, severity = "Аренда недоступна", "critical"
        elif status.get("bikes_available") == 0:
            issue, severity = "Нет транспорта", "critical"
        elif status.get("docks_available") == 0:
            issue, severity = "Нет свободных мест", "critical"
            badge_severity = "warning"
        elif (status.get("bikes_disabled") or 0) + (status.get("docks_disabled") or 0):
            issue, severity = "Есть неисправные", "warning"
    return {
        **row,
        "issue": issue,
        "severity": severity,
        "badge_severity": badge_severity or severity,
        "state": status,
        "empty": quality == "fresh" and status.get("bikes_available") == 0,
        "priority": {"invalid": 0, "unknown": 1, "stale": 2}.get(quality, 3 if issue else 4),
    }


def system_notifications(snapshot, selectable_ids):
    labels = station_labels(rows=snapshot["stations"])
    alerts = []
    for row in snapshot["stations"]:
        view = station_view(row=row)
        if not view["issue"]:
            continue
        state = view["state"]
        observed = state.get("fetched_at") or row["valid_from"]
        if row["quality"] == "invalid":
            observed = state.get("checked_at") or observed
        elif row["quality"] == "stale":
            observed = min(state["reported_at"], state["checked_at"])
        key = urlencode({"issue": view["issue"], "observed": observed})
        alerts.append(
            {
                "station_id": row["station_id"],
                "name": labels[row["station_id"]],
                "selectable": row["station_id"] in selectable_ids,
                "issue": view["issue"],
                "severity": view["severity"],
                "capacity_drop": row.get("capacity_drop", False),
                "message_id": sha256(key.encode()).hexdigest(),
            }
        )
    return sorted(
        alerts, key=lambda alert: (alert["severity"] != "critical", alert["name"].casefold())
    )


@router.get("/ui/operator")
async def operator(
    request: Request,
    principal: User,
    system_id: str | None = None,
    q: str = "",
    problems: bool = False,
    page: Annotated[int, Query(ge=1)] = 1,
    station_id: str = "",
    start: str = "",
    end: str = "",
    preset: str | None = None,
    compare: bool = False,
):
    ctx = await context(request=request, principal=principal, system_id=system_id, role="operator")
    system_id = ctx["system"]["id"]
    snapshot = await request.app.state.reads.snapshot(system_id, ctx["access"])
    boards = request.app.state.boards
    client_version = request.headers.get("X-Board-Version")
    patch_key = None
    if (
        client_version
        and request.headers.get("HX-Request")
        and request.headers.get("HX-Target") == "operator-board"
        and not request.headers.get("HX-History-Restore-Request")
        and not request.headers.get("X-Chart-Kind")
    ):
        # Одинаковые запросы после SSE используют один ответ в пределах снимка и зоны.
        patch_key = (
            system_id,
            ctx["access"],
            snapshot["as_of"],
            ctx["system_available"],
            tuple(request.query_params.multi_items()),
            client_version,
        )
        cached = boards.responses.get(patch_key)
        if cached is not None:
            return cached
    monitoring_rows = [
        row
        for row in snapshot["stations"]
        if ctx["system_available"]
        and row["age_seconds"] is not None
        and row["age_seconds"] <= MONITORING_MAX_AGE.total_seconds()
        and -90 <= row["lat"] <= 90
        and -180 <= row["lon"] <= 180
        and (row["lat"] or row["lon"])
    ]
    if request.headers.get("X-Chart-Kind"):
        if station_id and not any(row["station_id"] == station_id for row in monitoring_rows):
            raise HTTPException(404, "station_not_found")
        ctx["operator_view"] = True
        ctx["chart_station_ids"] = {row["station_id"] for row in monitoring_rows}
        result = await report_context(
            request=request,
            ctx=ctx,
            station_id=station_id,
            start=start,
            end=end,
            preset=preset,
            compare=compare,
        )
        return JSONResponse(result["chart_payload"])
    rows = [station_view(row=row) for row in monitoring_rows]
    fresh = [row for row in rows if row["quality"] == "fresh"]
    selected = [
        row
        for row in rows
        if q.casefold() in f"{row['name']} {row.get('address', '')} {row['station_id']}".casefold()
    ]
    selected.sort(key=lambda row: (row["priority"], row["name"]))
    labels = station_labels(rows=rows)
    notification_snapshot = snapshot
    if principal.role == "operator" and ctx["access"].regions is not None:
        # Право смотреть уведомления распространяется на всю проверенную систему.
        # Карта, список станций и SSE продолжают читать снимок доступных пользователю станций.
        notification_snapshot = await request.app.state.reads.snapshot(
            system_id=system_id, access=Access(role="operator", system_id=system_id, regions=None)
        )
    issues = system_notifications(snapshot=notification_snapshot, selectable_ids=labels.keys())
    return_slots = [
        row["state"]["docks_available"]
        for row in fresh
        if row["state"].get("is_installed")
        and row["state"].get("is_returning")
        and row["state"].get("docks_available") is not None
    ]
    days = request.query_params.get("days")
    board_filters = {
        "system_id": system_id,
        "station_id": station_id,
        "preset": preset or ("custom" if days or start or end else "day"),
        "compare": str(compare).lower(),
    }
    if board_filters["preset"] == "custom":
        if days:
            board_filters["days"] = days
        else:
            board_filters.update(start=start, end=end)
    ctx.update(
        operator_view=True,
        chart_stations=sorted(rows, key=lambda row: labels[row["station_id"]].casefold()),
        board_filters=board_filters,
        live_attention=issues,
        attention_count=len(issues),
        fresh_count=len(fresh),
        current_load=operator_load(rows=rows, station_id=station_id),
        return_slots=sum(return_slots) if return_slots else None,
        live_labels=labels,
        zone_has_stations=bool(monitoring_rows),
        snapshot=snapshot,
        station_id=station_id,
        q=q,
        problems=problems,
        page=page,
        rows=selected[(page - 1) * 100 : page * 100],
        count=len(rows),
        matched=len(selected),
        available=sum(
            row["state"]["bikes_available"]
            for row in fresh
            if row["state"].get("is_installed") and row["state"].get("is_renting")
        ),
        map_data=[
            {
                **{k: row.get(k) for k in ("station_id", "lat", "lon", "quality")},
                "empty": row["empty"],
                "name": labels[row["station_id"]],
            }
            for row in selected
            if not problems or row["empty"]
        ],
    )

    station = next((row for row in rows if row["station_id"] == station_id), None)
    ctx["station"] = station
    if station:
        nearby = [
            {**other, "distance": distance(a=station, b=other)}
            for other in fresh
            if other["station_id"] != station_id
            and other["state"]["bikes_available"] > 0
            and other["state"]["is_renting"]
            and other["state"]["is_installed"]
        ]
        ctx["nearby"] = sorted(nearby, key=lambda row: row["distance"])[:5]

    visible_ids = [row["station_id"] for row in rows]

    def zone_events():
        with get_database().session() as session:
            ctx["access"].apply(session)
            return [
                serialize(row)
                for row in session.scalars(
                    select(StationEvent)
                    .where(
                        StationEvent.system_id == system_id,
                        StationEvent.station_id.in_(visible_ids),
                    )
                    .order_by(StationEvent.id.desc())
                    .limit(20)
                )
            ]

    ctx["events"] = (
        await request.app.state.reads.read((system_id, "zone-events", ctx["access"]), zone_events)
        if visible_ids
        else []
    )
    fragment = request.headers.get("HX-Request") and not request.headers.get(
        "HX-History-Restore-Request"
    )
    if fragment and request.headers.get("HX-Target") != "operator-dashboard":
        update = boards.update(ctx=ctx, client_version=client_version, templates=templates)
        if update is not None:
            return boards.remember(key=patch_key, response=update)
        ctx["live_fragment"] = True
        return templates.TemplateResponse(request, "operator_board.html", ctx)

    boards.update(ctx=ctx, client_version=None, templates=templates)
    monitoring_ids = {row["station_id"] for row in monitoring_rows}
    if station_id and station_id not in monitoring_ids:
        raise HTTPException(404, "station_not_found")
    if monitoring_rows:
        ctx = await report_context(
            request=request,
            ctx=ctx,
            station_id=station_id,
            start=start,
            end=end,
            preset=board_filters["preset"],
            compare=compare,
        )
        ctx["catalog"] = [row for row in ctx["catalog"] if row["station_id"] in monitoring_ids]
    template = "operator_dashboard.html" if fragment else "operator.html"
    return templates.TemplateResponse(request, template, ctx)


def distance(a, b):
    lat1, lat2 = math.radians(a["lat"]), math.radians(b["lat"])
    dlat, dlon = lat2 - lat1, math.radians(b["lon"] - a["lon"])
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371 * 2 * math.asin(min(1, math.sqrt(value)))


def priority_stations(catalog, station_id, neighbor_count):
    if not station_id or len(catalog) <= 1000:
        return []
    station = next((row for row in catalog if row["station_id"] == station_id), None)
    if station is None:
        return []
    neighbors = sorted(
        (
            row
            for row in catalog
            if row["station_id"] != station_id
            and row.get("lat") is not None
            and row.get("lon") is not None
        ),
        key=lambda row: (distance(a=station, b=row), row["station_id"]),
    )
    return [station_id, *(row["station_id"] for row in neighbors[:neighbor_count])]


@router.post("/ui/{role}/station-updates")
async def station_updates(
    request: Request,
    principal: User,
    role: Literal["operator", "manager"],
    system_id: str,
    station_ids: Annotated[list[str], Body(min_length=1, max_length=100)],
    station_id: str = "",
):
    ctx = await context(request=request, principal=principal, system_id=system_id, role=role)
    reads = request.app.state.reads
    ids = tuple(sorted(set(station_ids)))
    selected = station_id if station_id in ids else ""
    if role == "operator":
        snapshot = await reads.read(
            (system_id, "current-station-batch", ids, ctx["access"]),
            lambda: reads.query(
                "snapshot", system_id, reads.settings.stale_after_s, ids, access=ctx["access"]
            ),
        )
        rows = [station_view(row=row) for row in snapshot["stations"]]
        updates = []
        for row in rows:
            state = row["state"]
            count = station_count(row=row)
            updates.append(
                {
                    "id": row["station_id"],
                    "count": count,
                    "bikes": state.get("bikes_available"),
                    "capacity": row.get("capacity"),
                    "issue": row["issue"],
                    "severity": row["badge_severity"],
                    "quality": row["quality"],
                    "empty": row["empty"],
                    "age": row["age_seconds"],
                    "reported": templates.env.filters["clock"](
                        state.get("reported_at"), ctx["system"]["timezone"]
                    ),
                }
            )
        ctx["current_load"] = operator_load(rows=rows, station_id=selected) if selected else None
    else:
        rows = await reads.read(
            (system_id, "station-insights", ids, ctx["access"]),
            lambda: reads.query(
                "station_insights", system_id, ids, access=ctx["access"], report=True
            ),
        )
        updates = []
        ctx["current_load"] = None
        for row in rows:
            known = (
                row["quality"] == "fresh"
                and row["occupancy"] is not None
                and (row["capacity"] or 0) > 0
            )
            bikes = row["capacity"] * row["occupancy"] if known else None
            updates.append(
                {
                    "id": row["station_id"],
                    "count": f"{round(bikes)} шт." if known else "Нет свежих данных",
                }
            )
            if row["station_id"] == selected and known:
                ctx["current_load"] = manager_load(samples=[(row["capacity"], bikes)])
        if selected and not ctx["current_load"]:
            recent = await reads.read(
                (system_id, "last-load", selected, ctx["access"]),
                lambda: reads.query(
                    "last_load", system_id, selected, access=ctx["access"], report=True
                ),
            )
            ctx["current_load"] = manager_load(
                samples=[(r["places"], r["bikes"]) for r in recent],
                observed_at=min((r["end"] for r in recent), default=None),
                averaged=True,
            )
    result = {"stations": updates}
    if selected and any(row["station_id"] == selected for row in rows):
        ctx.update(station_id=selected, station_labels=station_labels(rows=rows))
        result["load"] = templates.env.get_template("current_load.html").render(ctx)
        if role == "operator":
            station = next(row for row in rows if row["station_id"] == selected)
            ctx.update(
                station=station,
                live_labels=ctx["station_labels"],
                board_filters={
                    key: request.query_params[key]
                    for key in ("system_id", "preset", "start", "end", "days", "compare")
                    if key in request.query_params
                },
                q="",
                problems=False,
            )
            ctx["nearby"] = sorted(
                (
                    {**row, "distance": distance(a=station, b=row)}
                    for row in rows
                    if row["station_id"] != selected
                    and row["quality"] == "fresh"
                    and row["state"].get("bikes_available", 0) > 0
                    and row["state"].get("is_renting")
                    and row["state"].get("is_installed")
                ),
                key=lambda row: row["distance"],
            )[:5]
            result["summary"] = templates.env.get_template("station.html").render(ctx)

    return result


@router.get("/ui/operator/station")
def station_redirect(station_id: str, principal: User, system_id: str | None = None):
    params = {"station_id": station_id}
    if system_id:
        params["system_id"] = system_id
    return RedirectResponse(url=f"/ui/operator?{urlencode(params)}#operator-chart", status_code=303)


@router.get("/ui/stream")
async def ui_stream(request: Request, principal: User, system_id: str):
    access = live_access(principal, system_id)
    return await stream(request=request, system_id=system_id, access=access, user=principal)


async def public_demo_context(request):
    reads = request.app.state.reads
    system = await reads.read(
        (DEMO_SYSTEM_ID, "public-demo"),
        lambda: reads.query("public_demo_system", access=CATALOG_ACCESS),
    )
    if system is None:
        raise HTTPException(404, "demo_not_ready")
    return {"system": system, "system_available": True, "access": DEMO_ACCESS, "public_demo": True}


def total_load(samples, observed_at=None):
    if not samples:
        return None
    places = [capacity for capacity, _ in samples]
    return {
        "bikes": sum(bikes for _, bikes in samples),
        "places": sum(places) if None not in places else None,
        "stations": len(samples),
        "observed_at": observed_at,
    }


def manager_load(samples, observed_at=None, averaged=False):
    load = total_load(samples=samples, observed_at=observed_at)
    if load:
        load["bikes"] /= load["stations"]
        if load["places"] is not None:
            load["places"] /= load["stations"]
        load["averaged"] = averaged
    return load


def operator_load(rows, station_id):
    candidates = [
        r
        for r in rows
        if (not station_id or r["station_id"] == station_id)
        and r["quality"] in ("fresh", "stale")
        and r["state"].get("bikes_available") is not None
    ]
    fresh = [r for r in candidates if r["quality"] == "fresh"]
    samples = []
    for row in fresh or candidates:
        state = row["state"]
        bikes, capacity = state["bikes_available"], row.get("capacity")
        if capacity is None and state.get("docks_available") is not None:
            capacity = (
                bikes
                + state["docks_available"]
                + (state.get("bikes_disabled") or 0)
                + (state.get("docks_disabled") or 0)
            )
        samples.append((capacity, bikes))
    oldest = (
        min((r["state"]["reported_at"] for r in candidates), default=None) if not fresh else None
    )
    return total_load(samples=samples, observed_at=oldest)


def observed_places(total):
    bikes, docks = total["bikes_mean"], total["docks_mean"]
    if (
        bikes is None
        or docks is None
        or not math.isclose(total["observed_seconds"], total["docks_observed_seconds"])
    ):
        return None
    return bikes + docks


def report_stock(report, station_ids):
    if station_ids is None:
        total = report["total"]
        return {"bikes": total["bikes_mean"], "places": observed_places(total=total)}
    return total_load(
        samples=[
            (observed_places(total=row), row["bikes_mean"])
            for row in report["ranking"]
            if row["station_id"] in station_ids and row["bikes_mean"] is not None
        ]
    )


def next_day_reference(start, day, zone, series):
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
    starts = [datetime.fromisoformat(row["bucket_start"]) for row in series]
    rows = []
    tick = start
    while tick < end:
        local = tick.astimezone(zone)
        source = datetime.combine(local.date() - timedelta(days=7), local.timetz()).replace(
            fold=local.fold
        )
        instant = source.astimezone(UTC)
        index = bisect_right(starts, instant) - 1
        step = timedelta(minutes=10)
        midnight = datetime.combine(local.date(), time.min, tzinfo=zone).astimezone(UTC)
        finish = min(end, midnight + ((tick - midnight) // step + 1) * step)
        if (
            instant.astimezone(zone).replace(tzinfo=None) == source.replace(tzinfo=None)
            and index >= 0
            and instant < datetime.fromisoformat(series[index]["bucket_end"])
        ):
            rows.append(
                {
                    **series[index],
                    "bucket_start": tick.isoformat(),
                    "bucket_end": min(
                        finish,
                        tick + (datetime.fromisoformat(series[index]["bucket_end"]) - instant),
                    ).isoformat(),
                }
            )
        tick = finish
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "source_start_day": (start.astimezone(zone).date() - timedelta(days=7)).isoformat(),
        "target_start_day": start.astimezone(zone).date().isoformat(),
        "source_day": (day - timedelta(days=7)).isoformat(),
        "target_day": day.isoformat(),
        "series": rows,
    }


def station_total_series(series, stations):
    totals = {}
    for samples in stations.values():
        for stamp, bikes, bike_coverage, docks, dock_coverage in samples:
            bucket = totals.setdefault(stamp, {})
            if bike_coverage:
                bucket["bikes_total"] = bucket.get("bikes_total", 0) + bikes / bike_coverage
            if dock_coverage:
                bucket["docks_total"] = bucket.get("docks_total", 0) + docks / dock_coverage
    return [
        {**row, **totals.get(datetime.fromisoformat(row["bucket_start"]).timestamp(), {})}
        for row in series
    ]


async def report_context(request, ctx, station_id, start, end, preset, compare):
    system_id, access = ctx["system"]["id"], ctx["access"]
    if preset is not None and preset not in REPORT_PERIODS:
        raise ValueError("Выберите период из списка")
    days = request.query_params.get("days")
    # Старые ссылки и экспорт передают даты без параметра preset.
    preset = preset or ("custom" if days or start or end else "month")
    timezone = ctx["system"]["timezone"]
    reads = request.app.state.reads
    demo = system_id == DEMO_SYSTEM_ID
    anchor = None
    if preset != "custom":
        start = end = ""
        if demo:
            anchor = await reads.read(
                (system_id, "last-observed-bucket", access),
                lambda: reads.query("last_observed_bucket", system_id, access=access),
            )
        else:
            # Общая граница скользящих периодов сохраняет ключ отчёта до сброса кэша.
            anchor = await reads.read(
                key=(system_id, "report-anchor", access),
                loader=lambda: datetime.now(tz=UTC),
            )
    elif not days and (not start or not end):
        raise ValueError("Укажите начало и конец периода")
    if preset == "custom" and days:
        left, right = parse_calendar_period(days=days, timezone=timezone)
    else:
        left, right = parse_period(
            start=start, end=end, timezone=timezone, preset=preset, anchor=anchor
        )

    chart_kind = request.headers.get("X-Chart-Kind")
    if chart_kind and (
        chart_kind not in {"report", "profile", "demand", "forecast"}
        or (ctx.get("operator_view") and chart_kind != "report")
    ):
        raise HTTPException(404, "chart_not_found")

    async def load(a, b, scope_station):
        return await reads.read(
            (system_id, "report", scope_station, a, b, access),
            lambda: reads.query(
                "report", system_id, a, b, scope_station or None, access=access, report=True
            ),
        )

    previous_start = left - (right - left)
    report = await load(a=left, b=right, scope_station=station_id)
    previous = (
        await load(a=previous_start, b=left, scope_station=station_id)
        if compare and chart_kind in (None, "report")
        else None
    )

    zone = ZoneInfo(timezone)
    chart_dates_only = right - left >= timedelta(days=7) or right.astimezone(
        zone
    ) - left.astimezone(zone) >= timedelta(days=7)
    if preset == "custom" and days:
        first, last = map(date.fromisoformat, days.split("/"))
        chart_dates_only = (last - first).days >= 6
    if chart_kind:
        keys = {
            "report": ("series",),
            "demand": ("departures",),
            "profile": ("profile",),
            "forecast": ("forecast",),
        }[chart_kind]
        ctx["chart_payload"] = {
            "report": {k: report[k] for k in ("start", "end", *keys)},
            "previous": {k: previous[k] for k in ("start", "end", "series")} if previous else None,
            "dates_only": chart_dates_only,
        }

        async def chart_stations(a, b, resolution):
            buckets = await reads.read(
                (system_id, "station-buckets", a, b, access),
                lambda: reads.query(
                    "station_buckets",
                    system_id,
                    a,
                    b,
                    resolution,
                    timezone,
                    access=access,
                    report=True,
                ),
            )
            allowed = ctx.get("chart_station_ids")
            return {
                station: samples
                for station, samples in buckets.items()
                if allowed is None or station in allowed
            }

        stacked = (
            chart_kind == "report"
            and not station_id
            and request.query_params.get("by_station") == "true"
        )
        if stacked:
            ctx["chart_payload"]["report"]["stations"] = await chart_stations(
                a=left, b=right, resolution=report["resolution"]
            )
            if previous:
                stations = await chart_stations(
                    a=previous_start, b=left, resolution=previous["resolution"]
                )
                ctx["chart_payload"]["previous"]["series"] = station_total_series(
                    series=previous["series"], stations=stations
                )
        if (
            chart_kind == "report"
            and not ctx.get("operator_view")
            and request.query_params.get("next_day") == "true"
        ):
            target = (right - timedelta(microseconds=1)).astimezone(zone).date() + timedelta(days=1)
            source = target - timedelta(days=7)
            source_start = datetime.combine(
                right.astimezone(zone).date() - timedelta(days=7), time.min, tzinfo=zone
            ).astimezone(UTC)
            source_end = datetime.combine(
                source + timedelta(days=1), time.min, tzinfo=zone
            ).astimezone(UTC)
            past = await load(a=source_start, b=source_end, scope_station=station_id)
            series = past["series"]
            if stacked:
                stations = await chart_stations(
                    a=source_start, b=source_end, resolution=past["resolution"]
                )
                series = station_total_series(series=series, stations=stations)
            ctx["chart_payload"]["reference"] = next_day_reference(
                start=right.astimezone(UTC), day=target, zone=zone, series=series
            )
        return ctx

    def catalog():
        with get_database().session() as session:
            access.apply(session)
            return [
                serialize(row)
                for row in session.scalars(
                    select(Station)
                    .where(Station.system_id == system_id, Station.valid_to.is_(None))
                    .order_by(Station.name)
                )
            ]

    stock_ids = ctx["live_labels"].keys() if ctx.get("operator_view") and not station_id else None
    report_filters = {"preset": preset, "compare": str(compare).lower()}
    if not ctx.get("public_demo"):
        report_filters["system_id"] = system_id
    if preset == "custom":
        report_filters.update(start=left.isoformat(), end=right.isoformat())
    ctx.update(
        report=report,
        report_filters=report_filters,
        previous=previous,
        chart_dates_only=chart_dates_only,
        stock=report_stock(report=report, station_ids=stock_ids),
        previous_stock=report_stock(report=previous, station_ids=stock_ids) if previous else None,
        is_demo=demo,
        periods=REPORT_PERIODS,
        station_id=station_id or "",
        compare=compare,
        catalog=await reads.read((system_id, "report-catalog", access), catalog),
        start=left.isoformat(),
        end=right.isoformat(),
        preset=preset,
    )
    if not ctx.get("public_demo") and not ctx.get("operator_view"):
        ctx["priority_stations"] = priority_stations(
            catalog=ctx["catalog"], station_id=station_id, neighbor_count=15
        )
    station_names = ctx["station_labels"] = station_labels(rows=ctx["catalog"])
    insights = [
        row for row in report["insights"] if not station_id or row["station_id"] == station_id
    ]
    if not ctx.get("operator_view"):
        capacities = {row["station_id"]: row.get("capacity") for row in ctx["catalog"]}
        ctx["current_load"] = manager_load(
            samples=[
                (capacity, capacity * row["occupancy"])
                for row in insights
                if row["quality"] == "fresh"
                and row.get("occupancy") is not None
                and (capacity := capacities.get(row["station_id"]) or 0) > 0
            ]
        )
        if not ctx["current_load"]:
            recent = await reads.read(
                (system_id, "last-load", station_id, access),
                lambda: reads.query("last_load", system_id, station_id, access=access, report=True),
            )
            ctx["current_load"] = manager_load(
                samples=[(r["places"], r["bikes"]) for r in recent],
                observed_at=min((r["end"] for r in recent), default=None),
                averaged=True,
            )
    ctx["attention"] = attention_items(insights=insights, station_names=station_names)
    ctx["has_insights"] = bool(insights)
    return ctx


def attention_items(insights, station_names):
    items = []
    for row in insights:
        key = row["station_id"]
        if row["quality"] != "fresh":
            issue = {
                "stale": "Данные устарели",
                "invalid": "Данные недостоверны",
                "unknown": "Нет данных",
            }.get(row["quality"], "Статус неизвестен")
            actions = [("warning", issue, "Проверьте связь с источником данных.")]
        else:
            actions = []
            if row.get("renting") is False:
                actions.append(
                    ("critical", "Аренда приостановлена", "Проверьте причину блокировки.")
                )
            if row.get("disabled"):
                actions.append(
                    ("warning", "Есть неисправности", "Передайте станцию на обслуживание.")
                )
            if row["empty_seconds"] >= 600:
                actions.append(
                    ("warning", "Станция пустовала", "Проверьте, нужно ли пополнить станцию.")
                )
            if row["full_seconds"] > 0:
                actions.append(
                    ("warning", "Станция была заполнена", "Проверьте, нужно ли освободить места.")
                )
        if actions:
            items.append(
                {
                    "id": key,
                    "name": station_names.get(key, key),
                    "actions": actions,
                    "as_of": row["as_of"],
                }
            )
    return sorted(items, key=lambda item: item["name"].casefold())


@router.get("/ui/manager")
async def manager(
    request: Request,
    principal: User,
    system_id: str | None = None,
    station_id: str = "",
    start: str = "",
    end: str = "",
    preset: str | None = None,
    compare: bool = False,
):
    ctx = await context(request=request, principal=principal, system_id=system_id, role="manager")
    report = await report_context(
        request=request,
        ctx=ctx,
        station_id=station_id,
        start=start,
        end=end,
        preset=preset,
        compare=compare,
    )
    return render_report(request=request, ctx=report)


@router.get("/demo")
async def demo(
    request: Request,
    station_id: str = "",
    start: str = "",
    end: str = "",
    preset: str | None = None,
    compare: bool = False,
):
    ctx = await public_demo_context(request=request)
    report = await report_context(
        request=request,
        ctx=ctx,
        station_id=station_id,
        start=start,
        end=end,
        preset=preset,
        compare=compare,
    )
    return render_report(request=request, ctx=report)


def render_report(request, ctx):
    if "chart_payload" in ctx:
        return JSONResponse(ctx["chart_payload"])
    template = (
        "manager_board.html"
        if request.headers.get("HX-Request")
        and not request.headers.get("HX-History-Restore-Request")
        else "manager.html"
    )
    return templates.TemplateResponse(request, template, ctx)


@router.get("/ui/report.csv")
async def report_csv(
    request: Request,
    principal: User,
    system_id: str | None = None,
    station_id: str = "",
    start: str = "",
    end: str = "",
    preset: str | None = None,
):
    ctx = await context(request=request, principal=principal, system_id=system_id, role="manager")
    report = await report_context(
        request=request,
        ctx=ctx,
        station_id=station_id,
        start=start,
        end=end,
        preset=preset,
        compare=False,
    )
    return render_report_csv(ctx=report)


@router.get("/demo/report.csv")
async def demo_report_csv(
    request: Request,
    station_id: str = "",
    start: str = "",
    end: str = "",
    preset: str | None = None,
):
    ctx = await public_demo_context(request=request)
    report = await report_context(
        request=request,
        ctx=ctx,
        station_id=station_id,
        start=start,
        end=end,
        preset=preset,
        compare=False,
    )
    return render_report_csv(ctx=report)


def render_report_csv(ctx):
    report = ctx["report"]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "system",
            "station",
            "timezone",
            "requested_start",
            "requested_end",
            "resolution",
            "processed_until",
            "movement_estimate",
            "bounds",
        ]
    )

    def safe(value):
        value = str(value or "")
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

    writer.writerow(
        [
            safe(ctx["system"]["id"]),
            safe(ctx["station_id"]),
            ctx["system"]["timezone"],
            report["start"],
            report["end"],
            report["resolution"],
            report["processed_until"],
            "lower_bound",
            "clipped_10m_edges; partial buckets estimated",
        ]
    )
    fields = [
        "bucket_start",
        "bucket_end",
        "estimated",
        "observed_seconds",
        "bikes_mean",
        "docks_mean",
        "empty_seconds",
        "full_seconds",
        "bikes_added",
        "bikes_removed",
    ]
    writer.writerow(fields)
    writer.writerows([[row.get(key, "") for key in fields] for row in report["series"]])
    return Response(
        "\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gbfs-report.csv"'},
    )


@router.get("/register")
def register_page(request: Request):
    with get_database().transaction() as session:
        systems = registration.web_systems(session)
    return templates.TemplateResponse(request, "register.html", {"systems": systems, "values": {}})


@router.post("/register")
async def register_submit(request: Request):
    form = await request.form()
    # Сохраняются только несекретные поля для повторного заполнения формы.
    values = {
        "username": str(form.get("username", ""))[:100],
        "system_id": str(form.get("system_id", ""))[:200],
    }
    error, status = None, 422
    body = None
    try:
        body = Register.model_validate(
            {
                "username": form.get("username"),
                "system_id": form.get("system_id"),
                "password": form.get("password"),
            }
        )
    except ValidationError:
        error = (
            "Логин: 1–100 символов (латинские буквы, цифры, _, ., @, -). "
            "Пароль: от 12 до 1024 символов. Выберите систему."
        )
    if body is not None and body.password.get_secret_value() != form.get("password_confirm"):
        error = "Пароли не совпадают. Введите их ещё раз."

    def create_account():
        with get_database().transaction() as session:
            return registration.register(session, body, get_settings())

    if error is None:
        try:
            pair = await run_in_threadpool(create_account)
        except HTTPException as exc:
            if exc.detail not in ("username_taken", "system_not_found"):
                raise
            error, status = ERRORS[exc.detail], exc.status_code
        else:
            response = RedirectResponse("/ui/operator", 303)
            cookies(response, pair, request)
            return response

    def choices():
        with get_database().transaction() as session:
            return registration.web_systems(session)

    systems = await run_in_threadpool(choices)
    return templates.TemplateResponse(
        request,
        "register.html",
        {
            "systems": systems,
            "values": values,
            "error": error,
        },
        status_code=status,
    )

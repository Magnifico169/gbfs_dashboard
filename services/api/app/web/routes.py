"""Jinja/HTMX-интерфейс использует тот же сервис чтения и RLS, что JSON API."""

import csv
import io
import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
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
from app.web.security import PUBLIC_DEMO_PATHS, is_browser_path

router = APIRouter(include_in_schema=False)
WEB_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=WEB_DIR / "templates")
templates.env.globals["asset_version"] = sha256(
    b"".join(
        (WEB_DIR / "static" / name).read_bytes() for name in ("app.css", "app.js", "chart-math.js")
    )
).hexdigest()[:12]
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
    .isoformat(timespec="milliseconds")
)
templates.env.filters["query"] = lambda value: urlencode(value)
templates.env.filters["number"] = lambda value: "—" if value is None else f"{value:,.1f}"
templates.env.filters["clock"] = lambda value, zone="UTC": (
    datetime.fromisoformat(value).astimezone(ZoneInfo(zone)).strftime("%d.%m.%Y %H:%M:%S %Z")
    if value
    else "нет данных"
)

ERRORS = {
    "username_taken": "Этот логин уже занят. Выберите другой.",
    "registration_rate_limited": "Слишком много попыток регистрации или входа. Подождите минуту.",
    "invalid_credentials": "Неверный логин или пароль, либо сеанс истёк.",
    "scope_required": (
        "Зона не назначена или система не выбрана. Укажите свою систему; "
        "назначение зоны выполняет администратор."
    ),
    "scope_empty": (
        "В назначенной зоне нет доступных регионов. "
        "Обратитесь к администратору или войдите в другую систему."
    ),
    "system_forbidden": "Эта система недоступна вашей учётной записи.",
    "cannot_remove_own_admin_access": "Сохраните свою роль администратора и активный статус.",
    "zone_in_use": "Зона назначена пользователям. Сначала отзовите назначения.",
    "zone_system_or_default_immutable": "У системной зоны нельзя изменить название или систему.",
    "zone_system_mismatch": "Выбранная зона принадлежит другой системе.",
    "default_zone_name_reserved": "Название зарезервировано для системной зоны.",
    "unknown_region": "Выбранный регион отсутствует в справочнике этой системы.",
    "user_not_found": "Пользователь не найден.",
    "zone_not_found": "Зона не найдена.",
    "role_forbidden": "Этот экран недоступен для вашей роли.",
    "demo_not_ready": "Учебный набор ещё не загружен.",
    "station_not_found": "Станция не найдена в вашей зоне.",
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


@router.get("/")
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
    destination = {"admin": "/ui/admin", "manager": "/ui/manager", "operator": "/ui/operator"}[
        principal.role
    ]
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
    if not issue:
        if not status.get("is_installed") or not status.get("is_renting"):
            issue = "Аренда недоступна"
        elif status.get("bikes_available") == 0:
            issue = "Нет транспорта"
        elif status.get("docks_available") == 0:
            issue = "Нет свободных мест"
        elif (status.get("bikes_disabled") or 0) + (status.get("docks_disabled") or 0):
            issue = "Есть неисправные"
    return {
        **row,
        "issue": issue,
        "state": status,
        "priority": {"invalid": 0, "unknown": 1, "stale": 2}.get(quality, 3 if issue else 4),
    }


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
    rows = [
        station_view(row)
        for row in monitoring_rows
        if not station_id or row["station_id"] == station_id
    ]
    if station_id and not rows:
        raise HTTPException(404, "station_not_found")
    fresh = [row for row in rows if row["quality"] == "fresh"]
    selected = [
        row
        for row in rows
        if (not problems or row["issue"])
        and q.casefold() in f"{row['name']} {row.get('address', '')} {row['station_id']}".casefold()
    ]
    selected.sort(key=lambda row: (row["priority"], row["name"]))
    labels = station_labels(rows=rows)
    issues = [row for row in selected if row["issue"]]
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
        board_filters=board_filters,
        live_attention=issues[:8],
        attention_count=len(issues),
        fresh_count=len(fresh),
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
                **{k: row.get(k) for k in ("station_id", "lat", "lon", "quality", "issue")},
                "name": labels[row["station_id"]],
            }
            for row in selected
        ],
    )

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
        await request.app.state.reads.read(
            (system_id, "zone-events", ctx["access"], station_id), zone_events
        )
        if visible_ids
        else []
    )
    fragment = request.headers.get("HX-Request") and not request.headers.get(
        "HX-History-Restore-Request"
    )
    if fragment and request.headers.get("HX-Target") != "operator-dashboard":
        ctx["live_fragment"] = True
        return templates.TemplateResponse(request, "operator_board.html", ctx)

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
        monitoring_ids = {row["station_id"] for row in monitoring_rows}
        ctx["catalog"] = [row for row in ctx["catalog"] if row["station_id"] in monitoring_ids]
    ctx["operator_view"] = True
    template = "operator_dashboard.html" if fragment else "operator.html"
    return templates.TemplateResponse(request, template, ctx)


def distance(a, b):
    lat1, lat2 = math.radians(a["lat"]), math.radians(b["lat"])
    dlat, dlon = lat2 - lat1, math.radians(b["lon"] - a["lon"])
    value = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371 * 2 * math.asin(min(1, math.sqrt(value)))


@router.get("/ui/operator/station")
async def station(
    request: Request,
    principal: User,
    station_id: str,
    system_id: str | None = None,
    before: Annotated[int | None, Query(gt=0)] = None,
):
    ctx = await context(request, principal, system_id, "operator")
    system_id, access = ctx["system"]["id"], ctx["access"]
    reads = request.app.state.reads
    snapshot = await reads.snapshot(system_id, access)
    row = next((row for row in snapshot["stations"] if row["station_id"] == station_id), None)
    if row is None:
        raise HTTPException(404, "station_not_found")
    nearby = [
        {**station_view(other), "distance": distance(row, other)}
        for other in snapshot["stations"]
        if other["station_id"] != station_id
        and other["quality"] == "fresh"
        and other["status"]["bikes_available"] > 0
        and other["status"]["is_renting"]
        and other["status"]["is_installed"]
    ]
    nearby.sort(key=lambda item: item["distance"])
    end = datetime.now(UTC)
    start = end - timedelta(days=1)
    rollups = await reads.read(
        (system_id, "rollups", station_id, start, end, access),
        lambda: reads.query(
            "rollups", system_id, station_id, start, end, "10m", access=access, report=True
        ),
    )
    events = await reads.read(
        (system_id, "events", station_id, before, access),
        lambda: reads.query("events", system_id, station_id, 50, before, access=access),
    )
    ctx.update(
        station=station_view(row),
        snapshot=snapshot,
        nearby=nearby[:5],
        rollups=rollups,
        events=events,
    )
    return templates.TemplateResponse(request, "station.html", ctx)


@router.get("/ui/stream")
async def ui_stream(request: Request, principal: User, system_id: str):
    access = live_access(principal, system_id)
    return await stream(request, system_id, access, principal)


async def public_demo_context(request):
    reads = request.app.state.reads
    system = await reads.read(
        (DEMO_SYSTEM_ID, "public-demo"),
        lambda: reads.query("public_demo_system", access=CATALOG_ACCESS),
    )
    if system is None:
        raise HTTPException(404, "demo_not_ready")
    return {"system": system, "system_available": True, "access": DEMO_ACCESS, "public_demo": True}


def observed_stock(total):
    bikes, docks = total["bikes_mean"], total["docks_mean"]
    if (
        bikes is None
        or docks is None
        or not math.isclose(total["observed_seconds"], total["docks_observed_seconds"])
    ):
        return None
    places = bikes + docks
    return {"bikes": bikes, "places": places} if places else None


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
    elif not days and (not start or not end):
        raise ValueError("Укажите начало и конец периода")
    if preset == "custom" and days:
        left, right = parse_calendar_period(days=days, timezone=timezone)
    else:
        left, right = parse_period(
            start=start, end=end, timezone=timezone, preset=preset, anchor=anchor
        )

    async def load(a, b):
        return await reads.read(
            (system_id, "report", station_id, a, b, access),
            lambda: reads.query(
                "report", system_id, a, b, station_id or None, access=access, report=True
            ),
        )

    report = await load(left, right)
    previous = await load(left - (right - left), left) if compare else None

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

    report_filters = {"preset": preset, "compare": str(compare).lower()}
    if not ctx.get("public_demo"):
        report_filters["system_id"] = system_id
    if preset == "custom":
        report_filters.update(start=left.isoformat(), end=right.isoformat())
    ctx.update(
        report=report,
        report_filters=report_filters,
        previous=previous,
        stock=observed_stock(total=report["total"]),
        previous_stock=observed_stock(total=previous["total"]) if previous else None,
        is_demo=demo,
        periods=REPORT_PERIODS,
        station_id=station_id or "",
        compare=compare,
        catalog=await reads.read((system_id, "report-catalog", access), catalog),
        start=left.isoformat(),
        end=right.isoformat(),
        preset=preset,
    )
    regions = {}
    station_names = ctx["station_labels"] = station_labels(rows=ctx["catalog"])
    insights = [
        row for row in report["insights"] if not station_id or row["station_id"] == station_id
    ]
    ctx["attention"] = attention_items(insights=insights, station_names=station_names)
    ctx["has_insights"] = bool(insights)
    for row in ctx["catalog"]:
        name = row.get("region_id") or "Без региона"
        region = regions.setdefault(name, {"count": 0, "capacity": 0})
        region["count"] += 1
        region["capacity"] += row.get("capacity") or 0
    ctx["regions"] = regions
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
            actions = [(issue, "Проверьте связь с источником данных.")]
        else:
            actions = []
            if row.get("renting") is False:
                actions.append(("Аренда приостановлена", "Проверьте причину блокировки."))
            if row.get("disabled"):
                actions.append(("Есть неисправности", "Передайте станцию на обслуживание."))
            if row["empty_seconds"] >= 600:
                actions.append(("Станция пустовала", "Проверьте, нужно ли пополнить станцию."))
            if row["full_seconds"] > 0:
                actions.append(("Станция была заполнена", "Проверьте, нужно ли освободить места."))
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

"""Monthly planner for loopback or a VPN proxy."""

import argparse
from collections import OrderedDict
from contextlib import asynccontextmanager
from calendar import monthrange
from datetime import date, datetime, timedelta
from pathlib import Path
import hmac
import json
import re
import sys
from secrets import token_bytes, token_hex
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4
from .compat import TOKYO

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader, select_autoescape
import uvicorn

from . import closing, horizon, years, web_items, web_table, backup, calculate, export, web_download, web_scenarios
from .db import DEFAULT_DB, DatabaseError, open_database, open_readonly
from .loading import load_planner_data, read_planner_data, whole
from .reconciliation import pending
from .store import (
    Change, ConflictError, NoUndo, NotFoundError, StoreError, UndoUnavailable,
    latest_undo, preview_undo, save_operation, undo_operation,
)
from .web_edit import (
    CATEGORIES, FIELDS, OPERATIONS, FormError, build_changes, check_calculable, context_for,
    day_value, flow_label, can_save_plan_directly, integer, plan_impacts, require_flow, snapshot_values,
)
from .web_balance import (
    OPERATIONS as BALANCE_OPERATIONS, apply_balance_change, balance_changes, balance_context,
)
from .web_chart import build_chart, build_total_chart, chart_end
from . import restore as restoring, web_master, web_outlook, web_recurrences, web_subscriptions
from .recurrences import paying, months_text
from .variance import monthly_variance
from .web_undo import GROWN, RECURRENCE_OPERATIONS, operation_title, undo_context, undo_label, history_context
from .web_view import KINDS, balance_text, build_month_view, build_minimum_view, default_account, yen


class ConfirmationRequired(Exception):
    """The proposed edit needs a review before it can be saved."""


class NoPlanChanges(Exception):
    """Leave the write transaction without advancing the revision or writing a receipt."""


def modal_request(request):
    return (request.headers.get("HX-Request") == "true"
            and request.headers.get("X-Planner-Modal") == "true")


DEFAULT_PORT = 8896
ASSETS = Path(__file__).resolve().parent
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; "
                               "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


SPANS = {"3": "3か月", "6": "6か月", "12": "12か月", "all": "計画末まで"}
TABS = {"/table": "資金計画", "/items": "収入・支出", "/": "見通し", "/daily": "日ごと", "/overview": "全体", "/recurrences": "決まりの一覧",
        "/subscriptions": "サブスク", "/settings": "設定"}
PARTS = {"chart": "chart.html", "daily": "daily.html", "month": "month_update.html"}
DAYS = {"moving": "動きのある日", "all": "全日"}
QUERY_VALUES = {
    b"view": rb"month|forecast|table|items|overview|recurrences|subscriptions|settings",
    b"month": rb"[0-9]{4}-[0-9]{2}",
    b"account": rb"-?(?:0|[1-9][0-9]{0,18})",
    b"span": rb"3|6|12|all",
    b"days": rb"moving|all",
}


def parse_selection(query):
    values = {}
    for part in query.split(b"&") if query else ():
        key, _, value = part.partition(b"=")
        if key not in QUERY_VALUES or key.decode() in values or not re.fullmatch(QUERY_VALUES[key], value):
            raise ValueError("invalid selection")
        values[key.decode()] = value.decode()
    month = date.fromisoformat(values["month"] + "-01") if "month" in values else None
    account = int(values["account"]) if "account" in values else None
    return month, account, values.get("span", "3"), values.get("days", "moving")


def selection_url(month, account, span, days, tab="/daily"):
    if tab == "/":  # The outlook always starts today, so a month would mean the daily list.
        values = {} if span == "3" else {"span": span}
        if account is not None:
            values["account"] = account
        return tab + ("?" + urlencode(values) if values else "")
    values = {"month": month.isoformat()[:7], "days": days}
    if tab != "/daily" or account is not None or span != "3":
        values["span"] = span
        if account is not None:
            values["account"] = account
        if tab == "/daily":
            values["view"] = "month"
    return tab + "?" + urlencode(values)


def edit_tab(query, default="/daily"):
    for field in query.split(b"&"):
        key, _, value = field.partition(b"=")
        if key == b"view":
            return {b"month": "/daily", b"forecast": "/"}.get(value) or "/" + value.decode()
    return default


def edit_suffix(url, *, default_tab="/daily"):
    path, _, query = url.partition("?")
    if path != "/daily" or (default_tab != "/daily" and "view=month" not in query):
        view = {"/daily": "month", "/": "forecast"}.get(path) or path[1:]
        query += ("&" if query else "") + "view=" + view
    return "?" + query


def page_query(query):
    return "&".join(field for field in query.split("&") if not field.startswith("view="))


def month_bounds(data, today):
    today_month = today.replace(day=1)
    last = data.plan_end.replace(day=1)
    first_account_month = min((a.active_from.replace(day=1) for a in data.accounts), default=today_month)
    return min(first_account_month, today_month, last), last


def available_selection(data, today, selection):
    month, account, span, days = selection
    first, last = month_bounds(data, today)
    if month is None:
        month = min(today.replace(day=1), last)
    return min(max(month, first), last), account if account in data.account_names else None, span, days


def same_origin(request, host):
    expected = f'{request.scope["scheme"]}://{host}'
    origins = request.headers.getlist("origin")
    referers = request.headers.getlist("referer")
    if origins:
        if origins != [expected]:
            return False
        return True
    if len(referers) != 1:
        return False
    try:
        referer = urlsplit(referers[0])
    except ValueError:
        return False
    return f"{referer.scheme}://{referer.netloc}" == expected


async def read_form(request, allowed_fields=FIELDS):
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise FormError("フォームの送信形式が無効です。")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1_048_576:
            raise FormError("一度に送信できる行数を超えています。")
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode(), keep_blank_values=True, strict_parsing=True,
                          errors="strict", max_num_fields=20_000)
    except (ValueError, UnicodeError):
        raise FormError("フォームの入力が無効です。") from None
    if (fields.keys() - allowed_fields or any(len(v) != 1 for k, v in fields.items() if k != "selected")
        or any("\0" in value for values in fields.values() for value in values)):
        raise FormError("フォームの入力が無効です。")
    return {key: values if key == "selected" else values[0].replace("\r\n", "\n").replace("\r", "\n")
            for key, values in fields.items()}


def create_app(db_path, *, port=DEFAULT_PORT, today=None, instance_key=None, stop=None):
    db_path = Path(db_path)
    if not db_path.is_absolute():
        db_path = db_path.expanduser()
    attempted_day = None
    daily_notice = ()
    storage_notice = ""
    grow_notice, grow_tried, serving = "", None, False

    def grow(day):
        """Every page comes through here: a new half-year, more years wanted, and the first page after setup."""
        nonlocal grow_notice, grow_tried
        try:
            wanted = horizon.missing(db_path, day)
            if wanted and (day, wanted) != grow_tried:
                grow_tried = day, wanted  # What cannot be added is not tried again until something changes.
                first, last = wanted[2][:4], wanted[0][:4]
                grow_notice = (f"{first}年{'' if first == last else f'から{last}年'}分を追加できませんでした。"
                               "前からある予定は変わっていません。いまある年までは、今までどおり使えます。")
                horizon.extend(db_path, day)
                wanted = None
            if not wanted:
                grow_notice = ""
        except Exception:  # Whatever is wrong with the new year, nothing is written, the page says so, and it opens.
            pass

    def ensure_daily(day):
        nonlocal attempted_day, daily_notice
        if day == attempted_day:
            return
        # A failed daily attempt must not put disk I/O on each subsequent save.
        attempted_day = day
        try:
            result = backup.create(db_path, kind="daily", day=day)
            daily_notice = result.warnings if result else ()
        except DatabaseError:
            daily_notice = (backup.FAILURE,)

    @asynccontextmanager
    async def lifespan(app):
        nonlocal storage_notice, serving
        serving = True
        ensure_daily(today if today is not None else datetime.now(TOKYO).date())
        try:
            storage_notice = backup.permission_warning(db_path)
        except DatabaseError as error:
            storage_notice = str(error)
        yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False,
                  lifespan=lifespan)
    templates = Environment(
        loader=FileSystemLoader(ASSETS / "templates"),
        autoescape=select_autoescape(("html",), default=True),
    )
    templates.globals["categories"] = CATEGORIES
    templates.globals["balance_text"] = balance_text
    templates.filters["yen"] = yen
    templates.filters["months_text"] = months_text
    templates.filters["number"] = lambda value: f"{value:,}"
    templates.filters["signed_number"] = lambda value: f"{value:+,}" if value else "0"
    page = templates.get_template("month.html")
    error_page = templates.get_template("error.html")
    assets = {
        name: ((ASSETS / "static" / name).read_bytes(), media_type)
        for name, media_type in {
            "icon.ico": "image/x-icon",
            "table.css": "text/css",
            "table.js": "text/javascript",
            "items.css": "text/css",
            "items.js": "text/javascript",
            "planner.css": "text/css",
            "planner.js": "text/javascript",
            "alive.js": "text/javascript",
            "pages.js": "text/javascript",
            "alive_worker.js": "text/javascript",
            "vendor/htmx-2.0.11.min.js": "text/javascript",
            "vendor/htmx-LICENSE.txt": "text/plain",
        }.items()
    }
    editor_template = templates.get_template("editor.html")
    planner_template = templates.get_template("planner.html")
    undo_template = templates.get_template("undo.html")
    confirmation_key = token_bytes(32)
    stop_token = token_bytes(32).hex() if stop is not None else ""
    templates.globals["stop_token"] = stop_token
    templates.globals["backup_key"] = lambda: token_hex(16)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def error_page_response(request, message, status):
        if request is not None and modal_request(request):
            return HTMLResponse(templates.get_template("modal_error.html").render(message=message),
                                status_code=status, headers={"X-Planner-Modal-Error": "true"})
        return HTMLResponse(error_page.render(message=message), status_code=status)

    @app.middleware("http")
    async def check_request(request: Request, call_next):
        hosts = request.headers.getlist("host")
        edit_path = request.url.path.startswith("/edit/")
        if len(hosts) != 1 or hosts[0] not in allowed_hosts:
            response = error_page_response(request, "接続先の指定が無効です。", 400)
        elif request.method != "GET" and not (edit_path and request.method == "POST"):
            response = error_page_response(request, "指定された方法では操作できません。", 405)
            response.headers["Allow"] = "GET, POST" if edit_path else "GET"
        elif request.method == "POST" and not same_origin(request, hosts[0]):
            response = error_page_response(request, "更新元を確認できません。", 403)
        elif (not edit_path and request.url.path not in {"/history", *TABS, *("/parts/" + part for part in PARTS)}
              and request.scope["query_string"]):
            response = error_page_response(request, "クエリが無効です。", 400)
        else:
            try:
                response = await call_next(request)
            except Exception:
                # Exception text may contain amounts, names, or storage paths.
                response = error_page_response(request, "操作を処理できません。", 500)
        if edit_path:
            response.headers["Vary"] = "HX-Request, X-Planner-Modal, X-Planner-Snapshot"
        number = request.headers.get("X-Planner-Request", "")
        if request.headers.get("HX-Request") == "true" and re.fullmatch(r"[0-9]{1,16}", number):
            response.headers["X-Planner-Request"] = number
        if request.method == "POST" and request.headers.get("X-Planner-Page") == "true":
            response = await kept(response)
        response.headers.update(SECURITY_HEADERS)
        return response

    answers = OrderedDict()

    async def kept(response):
        """Tell static/pages.js where to go next: only an address can replace the page that is shown."""
        if "content-disposition" in response.headers or response.headers.get("X-Planner-Ending") == "true":
            return response
        target = response.headers.get("location")
        if target is None:
            body = (response.body if hasattr(response, "body")
                    else b"".join([part async for part in response.body_iterator]))
            target = "/shown/" + token_hex(16)
            answers[target] = body, response.status_code
            while len(answers) > 10:
                answers.popitem(last=False)
        return Response(status_code=204, headers={"X-Planner-Location": target})

    @app.get("/shown/{name}")
    async def shown(request: Request, name: str):
        if request.url.path not in answers:
            return error_page_response(request, "指定されたページがありません。", 404)
        body, status = answers[request.url.path]
        return HTMLResponse(body, status_code=status)

    if instance_key is not None:
        @app.get("/instance/{nonce}")
        async def instance(nonce: str):
            # Only a process that can read the data folder can give this answer.
            return Response(hmac.digest(instance_key, nonce.encode(), "sha256").hex(), media_type="text/plain")

    if stop is not None:
        watch = closing.Watch(stop, allowed_hosts)
        app.add_middleware(watch.around)
        templates.globals["run"] = watch.id

        @app.post("/edit/stop")
        async def stop_server(request: Request):
            try:
                form = await read_form(request, {"token"})
            except FormError as error:
                return error_page_response(request, str(error), 422)
            if not hmac.compare_digest(form.get("token", "").encode(), stop_token.encode()):
                return error_page_response(request, "送信元を確認できません。画面を開き直してください。", 403)
            watch.end()
            return HTMLResponse(templates.get_template("stopped.html").render(), headers={"X-Planner-Ending": "true"})

    @app.get("/static/{name:path}")
    async def static_asset(request: Request, name: str):
        if name not in assets:
            return error_page_response(request, "指定されたファイルがありません。", 404)
        content, media_type = assets[name]
        return Response(content, media_type=media_type)

    @app.post("/edit/years")
    async def change_years(request: Request):
        try:
            form = await read_form(request, {"years", "seen"})
            number = integer(form["years"], "年数を選んでください。") if "years" in form else None
            seen = form.get("seen")
            if (number is None) == (seen is None) or number is not None and not 1 <= number <= years.MOST:
                raise FormError("年数を選んでください。")
            if seen is not None and seen not in [note["key"] for note in horizon.news(db_path)]:
                seen = None  # Closed in another window already.
            years.write(db_path, years=number, seen=seen)
        except FormError as error:
            return error_page_response(request, str(error), 422)
        except (DatabaseError, OSError):
            return error_page_response(request, "保存できませんでした。もう一度お試しください。", 503)
        page = urlsplit(request.headers.get("referer", "")).path
        return RedirectResponse("/settings#years" if number is not None else page if page in TABS else "/table",
                                status_code=303)

    @app.post("/edit/items")
    @app.post("/edit/table")
    async def update_table(request: Request):
        day = today or datetime.now(TOKYO).date()
        try:
            data = load_planner_data(db_path, today=day)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 1_048_576:
                    raise FormError("一度に送信できる行数を超えています。")
                body.extend(chunk)
            args = json.loads(body), data, day, db_path, today, ensure_daily
            if request.url.path == "/edit/table":
                return JSONResponse(web_table.update(*args))
            if isinstance(args[0], dict) and args[0].get("action") in ("plan", "actual", "as_planned", "exclude", "undo"):
                notice = web_table.update(*args)["notice"]  # One month is one row of the daily sheet.
                return JSONResponse(web_items.view(db_path, day, notice))
            return JSONResponse(web_items.update(*args))
        except ConflictError:
            return JSONResponse("変更されています。画面を読み直してください。", 409)
        except (FormError, StoreError) as error:
            return JSONResponse(str(error), 422)
        except (ValueError, OverflowError):
            return JSONResponse("日付や金額の範囲を確認してください。", 422)

    @app.get("/history")
    async def history(request: Request):
        number = request.query_params.get("page", "1")
        if not re.fullmatch(rb"(?:page=[1-9][0-9]{0,15})?", request.scope["query_string"]):
            return error_page_response(request, "ページの指定が無効です。", 400)
        number = int(number)
        try:
            with open_readonly(db_path, today=today) as connection:
                records = connection.execute(
                    """SELECT saved_at, operation, payload FROM edit_history
                       ORDER BY id DESC LIMIT 51 OFFSET ?""", ((number - 1) * 50,)
                ).fetchall()
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)
        entries = [history_context(stamp, name, json.loads(payload))
                   for stamp, name, payload in records[:50]]
        return HTMLResponse(templates.get_template("history.html").render(
            entries=entries, number=number, more=len(records) > 50))

    @app.get("/")
    @app.get("/table")
    @app.get("/items")
    @app.get("/daily")
    @app.get("/overview")
    @app.get("/recurrences")
    @app.get("/subscriptions")
    @app.get("/settings")
    @app.get("/parts/{part}")
    async def monthly_page(request: Request):
        part = request.path_params.get("part", "")
        if part and part not in PARTS:
            return error_page_response(request, "指定された表示領域がありません。", 404)
        query = request.scope["query_string"]
        dates = {}
        if request.url.path == "/":
            fields = query.split(b"&") if query else []
            chosen = [field.decode("ascii", "replace").partition("=") for field in fields
                      if field.startswith((b"from=", b"to="))]
            dates = {key: value for key, _, value in chosen}
            if len(dates) != len(chosen):
                return error_page_response(request, "表示条件の指定が無効です。", 400)
            query = b"&".join(field for field in fields if not field.startswith((b"from=", b"to=")))
        try:
            requested, account_id, span, days = parse_selection(query)
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        fields = {field.partition(b"=")[0] for field in query.split(b"&")}
        tab = "/overview" if part == "chart" else "/daily" if part else request.url.path
        if b"view" in fields and (tab not in {"/", "/daily"} or edit_tab(query) != "/daily"):
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        # Addresses saved while the daily list was the first page.
        legacy = tab == "/" and fields & {b"month", b"days", b"view"}

        business_day = today if today is not None else datetime.now(TOKYO).date()
        if serving and not part:
            grow(business_day)
        try:
            data = load_planner_data(db_path, today=business_day)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

        if tab in ("/", "/table", "/items") and not data.accounts:
            return HTMLResponse(templates.get_template("welcome.html").render())
        if legacy:
            first, last = month_bounds(data, business_day)
            if requested is not None and not first <= requested <= last:
                return error_page_response(request, "指定された月は計画範囲外です。", 400)
            if account_id is not None and account_id not in data.account_names:
                return error_page_response(request, "指定された口座がありません。", 400)
            return RedirectResponse(
                ("/overview?" if b"view" not in fields and fields & {b"account", b"span"} else "/daily?")
                + query.decode(), status_code=303)

        snapshot = f"{business_day.isoformat()}:{data.revision}"
        if part and request.headers.get("X-Planner-Snapshot", snapshot) != snapshot:
            return Response(status_code=409, headers={"X-Planner-Snapshot": snapshot})

        if part and request.headers.get("HX-Request") != "true":
            month = requested or min(business_day.replace(day=1), data.plan_end.replace(day=1))
            return RedirectResponse(selection_url(month, account_id, span, days, tab), status_code=303)

        return render_planner(data, business_day, (requested, account_id, span, days), part=part, tab=tab,
                              dates=dates)

    def render_planner(data, business_day, selection, *, tab="/daily", part="", dates=None, edit=None, saved_revision=None, status=200, extra=None, modal_save=False, undone=False):
        requested, account_id, span, days = selection
        snapshot = f"{business_day}:{data.revision}"
        today_month = business_day.replace(day=1)
        first, last = month_bounds(data, business_day)
        month = requested or min(today_month, last)
        if not first <= month <= last:
            return error_page_response(None, "指定された月は計画範囲外です。", 400)
        if account_id is not None and account_id not in data.account_names:
            return error_page_response(None, "指定された口座がありません。", 400)

        end = month.replace(day=monthrange(month.year, month.month)[1])
        plan = None
        if tab == "/":
            period, period_error = web_outlook.read_period(dates, first, business_day, data.plan_end)
            plan = calculate(data.accounts, data.flows, data.adjustments, today=business_day,
                             display_start=min(period[0], business_day), plan_end=data.plan_end)
        elif tab in {"/daily", "/overview"}:
            plan = calculate(data.accounts, data.flows, data.adjustments, today=business_day,
                             display_start=month if tab == "/daily" else min(today_month, last),
                             plan_end=min(end, data.plan_end) if tab == "/daily" else data.plan_end)
        waiting = pending(data, business_day, plan) if plan and part != "daily" else {}
        context = dict(month=month, today=business_day, snapshot=snapshot,
                       plan_end=data.plan_end, fictional=data.fictional, account_names=data.account_names,
                       tab=tab, tab_title=TABS[tab], data=data, part=part,
                       daily_notice=daily_notice, storage_notice=storage_notice)
        if tab in {"/", "/overview"}:
            graph_end = chart_end(business_day, data.plan_end, span)
            graph_accounts = [
                account for account in data.accounts
                if business_day <= graph_end and account.active_from <= graph_end
                and (account.active_to is None or account.active_to >= business_day)
            ]
            selected_id = (account_id if any(a.id == account_id for a in graph_accounts)
                           else default_account(graph_accounts, plan, business_day) if tab == "/overview" else None)
            selected = next((a for a in graph_accounts if a.id == selected_id), None)
            context.update(
                chart=(build_chart(plan, selected, business_day, graph_end)
                       if selected or tab == "/overview" else
                       build_total_chart(plan, business_day, graph_end)),
                chart_name=data.account_names.get(selected_id, "生活資金合計"),
                chart_hidden=len(data.accounts) - len(graph_accounts),
            )
            if account_id is None or tab == "/":
                account_id = selected_id

        def url(**changes):
            return selection_url(**({"month": month, "account": account_id,
                                     "span": span, "days": days, "tab": tab} | changes))

        context.update(suffix=edit_suffix(url()), selection=url(),
                       recurrence_suffix=edit_suffix(url(), default_tab="/recurrences"),
                       tabs=[(path, label, url(tab=path)) for path, label in TABS.items()])
        if tab in {"/", "/overview"}:
            context.update(
                account_choices=[("生活資金合計", url(account=None), selected_id is None, "total")
                                 for _ in range(tab == "/")] + [(data.account_names[a.id], url(account=a.id),
                                  a.id == selected_id, str(a.id)) for a in graph_accounts],
                span_choices=[(label, url(span=value), value == span, value)
                              for value, label in SPANS.items()],
            )
        if tab == "/":
            context.update(
                unset=web_items.unset_text(data, business_day),
                outlook=web_outlook.build_outlook_view(data, plan, business_day, period),
                period=period, period_error=period_error, period_first=first,
                selection_fields=parse_qs(urlsplit(url()).query),
                daily_url=lambda day: f"{url(month=day.replace(day=1), account=None, span='3', tab='/daily')}#day-{day}",
            )
        if tab == "/daily":
            context.update(
                **build_month_view(data, plan, month, business_day, days),
                selection_fields=parse_qs(urlsplit(url()).query),
                month_choices=[
                    ("previous", "前月", month - timedelta(days=1) if month > first else None),
                    ("today", "今日の月", today_month if today_month <= last else None),
                    ("following", "翌月", end + timedelta(days=1) if month < last else None),
                ],
                month_url=lambda target: url(month=target),
                day_choices=[(label, url(days=value), value == days, value)
                             for value, label in DAYS.items()],
            )
        if tab == "/overview" and not part:
            context.update(**build_minimum_view(data, plan, business_day), variance=monthly_variance(data),
                           month_url=lambda target: url(month=target, tab="/daily"))
        if plan and part not in {"daily", "chart"}:
            month_filter = month if tab == "/daily" else None
            context["provisional_count"] = sum(
                flow.visibility == "visible" and flow.actual_state == "pending"
                and flow.forecast_on <= min(data.plan_end, business_day)
                and (month_filter is None or flow.forecast_on.replace(day=1) == month_filter) for flow in data.flows)
            context["waiting"] = [entry for entry in waiting.values()
                                  if month_filter is None or entry.on_date.replace(day=1) == month_filter]
        if not part:
            try:
                context.update(news=horizon.news(db_path), grown_titles=GROWN, grow_notice=grow_notice)
            except DatabaseError:
                pass  # The page itself is worth more than the message.
            if tab == "/table":
                context["sheet"] = web_table.sheet(data, business_day, db_path)
            if tab == "/items":
                context["items_sheet"] = web_items.view(db_path, business_day)
            if tab == "/settings":
                context.update(years_now=years.read(db_path)[0], year_choices=[
                    (number, years.shown_end(number, business_day)) for number in range(1, years.MOST + 1)])
                try:
                    context["generations"] = backup.generations(db_path)
                except DatabaseError as error:
                    context["generation_error"] = str(error)
                context["backup_kinds"] = backup.KINDS
                context["order_keys"] = {a.id: (uuid4().hex, uuid4().hex) for a in data.accounts}
                try:
                    revision, counts = export.preview(db_path)
                    if revision == data.revision:
                        context.update(export_counts={export.NAMES[table]: count for table, count in counts.items()})
                except DatabaseError:
                    pass  # The settings tab remains usable if the export preview is unavailable.
                download_form = {"snapshot": snapshot, "key": uuid4().hex}
                context.update(download_form=download_form,
                               download_token=confirmation_token("download", download_form))
                context.update(day=business_day, key=uuid4().hex, form={}, restore_key=uuid4().hex,
                               listed=context_for(data, business_day, "excluded", None, None)["listed"],
                               closed_balances=web_master.closed_balances(data, business_day))
            if tab == "/recurrences":
                context["cadences"] = web_recurrences.CADENCES
            if tab == "/subscriptions" and not (extra or {}).get("subscription_open"):
                context.update(web_subscriptions.list_context(data, business_day))
            context.update(extra or {})
            try:
                operation, saved_at, rows = latest_undo(db_path, expected_revision=data.revision)
            except NoUndo:
                pass
            except (UndoUnavailable, ConflictError, DatabaseError) as error:
                context["undo_unavailable"] = str(error)
            else:
                before = rows[0]["before"]
                context.update(undo=dict(revision=data.revision, saved_at=saved_at), undo_count=len(rows),
                               undo_title=operation_title(operation, before is None),
                               undo_label=undo_label(operation, rows))
                if operation in {"row-plan", "row-actual", "row-payday"}:
                    context["save_impacts"] = plan_impacts(data, rows[0]["id"], before,
                                                           forecast_edit=operation == "row-plan")
            context.update(edit or {})
            if edit:
                context["edit_url"] = edit["edit_path"] + context["suffix"]
            saved = saved_revision is not None
            context.update(saved=saved and not undone, saved_revision=saved_revision, modal_save=modal_save, undone=undone)
            template = templates.get_template("saved_tab.html") if modal_save else planner_template if saved else page
            headers = {"X-Planner-Snapshot": snapshot}
            if saved:
                headers["HX-Replace-Url"] = url()
                headers["X-Planner-Saved"] = "true"
                headers["X-Planner-Selection"] = url()
            return HTMLResponse(template.render(**context), status_code=status, headers=headers)

        return HTMLResponse(templates.get_template(PARTS[part]).render(**context),
                            headers={"HX-Push-Url": url(), "X-Planner-Snapshot": snapshot,
                                     "Vary": "HX-Request, X-Planner-Snapshot"})

    @app.post("/edit/download/{kind}")
    async def download(request: Request, kind: str):
        if kind not in {"csv", "backup"}:
            return error_page_response(request, "指定されたファイルがありません。", 404)
        try:
            if request.headers.getlist("HX-Request"):
                raise FormError("通常のフォームから保存してください。")
            form = await read_form(request, {"snapshot", "key", "token"})
            token = form.pop("token", "")
            if not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(
                token, confirmation_token("download", form)
            ):
                return error_page_response(request, "送信元を確認できません。設定タブを開き直してください。", 403)
            expected_day, revision = snapshot_values(form)

            def check_revision(current):
                day = today if today is not None else datetime.now(TOKYO).date()
                if (expected_day, revision) != (day, current):
                    raise ConflictError()

            stamp = datetime.now(TOKYO).strftime("%Y%m%d-%H%M")
            response, _ = web_download.prepare(db_path, kind, stamp, check_revision)
        except FormError as error:
            message, status = str(error), 400
        except ConflictError:
            message, status = "表示時の版から更新されています。設定タブを開き直してください。", 409
        except export.SizeLimit as error:
            message, status = str(error), 413
        except (DatabaseError, OSError):
            message, status = "ファイルを作成または検査できませんでした。", 503
        else:
            return response
        return error_page_response(request, message, status)

    backups = OrderedDict()

    @app.post("/edit/backup")
    async def manual_backup(request: Request):
        try:
            selection = parse_selection(request.scope["query_string"])
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        day = today if today is not None else datetime.now(TOKYO).date()
        try:
            data = load_planner_data(db_path, today=day)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)
        try:
            key = (await read_form(request, {"key"})).get("key") if request.headers.get("content-type") else None
        except FormError as error:
            return error_page_response(request, str(error), 422)
        try:
            if key is None or key not in backups:  # The same press sent twice is one backup.
                with open_database(db_path, today=day):
                    result = backup.create(db_path, day=day)
                backups[key] = "バックアップを作成しました。", *result.warnings
                while len(backups) > 10:
                    backups.popitem(last=False)
            notice = backups[key]
            status = 200
        except DatabaseError:
            notice = (backup.FAILURE,)
            status = 503
        return render_planner(data, day, available_selection(data, day, selection),
                              tab="/settings", status=status, extra={"backup_notice": notice})

    def render_saved(selection, tab, saved, *, modal=False, undone=False):
        # The write receipt is durable even if the follow-up read or render fails.
        try:
            business_day = today if today is not None else datetime.now(TOKYO).date()
            data = load_planner_data(db_path, today=business_day)
            return render_planner(data, business_day, available_selection(data, business_day, selection),
                                  tab=tab, saved_revision=saved.revision, modal_save=modal, undone=undone,
                                  extra={"receipt_is_current": data.revision == saved.revision})
        except Exception:
            if not modal:
                raise
            message = ("取り消しました。" if undone else "保存しました。") + "一覧を再表示して確認してください。"
            return HTMLResponse(templates.get_template("modal_error.html").render(message=message),
                                status_code=503, headers={"X-Planner-Modal-Error": "true"})

    def editor_fragment(name, context, *, status=200):
        return HTMLResponse(templates.get_template(name).render(modal=True, **context), status_code=status,
                            headers={"X-Planner-Editor": "true", "X-Planner-Selection": context["selection"]})

    def conflict_response(request, selection, tab, message, form=None, *, current=None):
        if current is None:
            day = today if today is not None else datetime.now(TOKYO).date()
            try:
                data = load_planner_data(db_path, today=day)
            except DatabaseError as error:
                return error_page_response(request, str(error), 503)
        else:
            day, data = current
        url = selection_url(*available_selection(data, day, selection), tab)
        submitted = {name: value for name, value in (form or {}).items()
                     if name not in {"snapshot", "key", "version", "confirmed", "fingerprint",
                                     "review", "step"}}
        context = dict(message=message, selection=url, submitted=submitted,
                       modal=modal_request(request))
        headers = {"X-Planner-Snapshot": f"{day}:{data.revision}", "X-Planner-Selection": url}
        if request.headers.get("HX-Request") == "true":
            headers["X-Planner-Editor"] = "true"
            template = "conflict.html"
        else:
            template = "conflict_page.html"
        return HTMLResponse(templates.get_template(template).render(**context),
                            status_code=409, headers=headers)

    def require_current_modal(request, data, day):
        if modal_request(request) and request.headers.get(
            "X-Planner-Snapshot", f"{day}:{data.revision}") != f"{day}:{data.revision}":
            raise ConflictError("業務日またはデータが変わりました。")

    def confirmation_token(target, form):
        payload = json.dumps([target, form], sort_keys=True, separators=(",", ":")).encode()
        return hmac.digest(confirmation_key, payload, "sha256").hex()

    web_scenarios.register(app, db_path, templates.get_template("scenario.html"),
                           lambda: today if today is not None else datetime.now(TOKYO).date(),
                           read_form, confirmation_token, error_page_response)

    @app.post("/edit/restore/{selected}")
    async def restore_backup(request: Request, selected: str):
        day = today if today is not None else datetime.now(TOKYO).date()
        try:
            if request.scope["query_string"]:
                raise FormError("クエリが無効です。")
            form = await read_form(request, {"snapshot", "key", "token"})
            token = form.pop("token", None)
            expected_day, revision = snapshot_values(form)
            if expected_day != day or load_planner_data(db_path, today=day).revision != revision:
                raise ConflictError()
            target = "restore:" + selected
            if token is None:
                change = restoring.preview(db_path, selected, day=day)
                names = dict.fromkeys([*change["now"]["balances"], *change["then"]["balances"]])
                balances = [(name, *(balance_text(change[side]["balances"][name])
                                     if name in change[side]["balances"] else "なし" for side in ("now", "then")))
                            for name in names]
                balances.append(("生活資金合計", *(balance_text(change[side]["total"]) for side in ("now", "then"))))
                return HTMLResponse(templates.get_template("restore.html").render(
                    change=change, balances=balances, kinds=backup.KINDS, selected=selected, form=form,
                    token=confirmation_token(target, form)))
            if not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(
                token, confirmation_token(target, form)
            ):
                return error_page_response(request, "送信元を確認できません。設定を開き直してください。", 403)
            warnings = restoring.restore_current(db_path, selected, day=day, expected_revision=revision)
            data = load_planner_data(db_path, today=day)
        except ConflictError:
            return error_page_response(request, "開いた後にデータまたは業務日が変わりました。設定を開き直してください。", 409)
        except FormError as error:
            return error_page_response(request, str(error), 422)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)
        return render_planner(data, day, (None, None, "3", "moving"), tab="/settings", extra={"backup_notice": (
            "控えに戻しました。戻す前の状態は、種類が「復元前」の控えに残っています。", *warnings)})

    @app.post("/edit/account-order/{selected}/{direction}")
    async def reorder_account(request: Request, selected: str, direction: str):
        tab = "/settings"
        form = None
        try:
            selection = parse_selection(request.scope["query_string"])
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        try:
            account = integer(selected, "口座の指定が無効です。", signed=True)
            if direction not in {"up", "down"}:
                raise FormError("並べ替えの指定が無効です。")
            form = await read_form(request, {"snapshot", "key"})
            day, revision = snapshot_values(form)

            def changes(connection):
                data = read_planner_data(connection)
                ids = list(data.account_positions)
                if account not in data.account_positions:
                    raise NotFoundError()
                index = ids.index(account)
                other = index + (-1 if direction == "up" else 1)
                if not 0 <= other < len(ids):
                    raise StoreError("この方向には移動できません。")
                neighbor = ids[other]
                return [
                    Change("accounts", {"position": data.account_positions[target]}, source,
                           data.account_versions[source])
                    for source, target in ((account, neighbor), (neighbor, account))
                ]

            saved = save_operation("master-order", changes, path=db_path, today=today,
                                   before_write=ensure_daily, with_connection=True,
                                   request_key=form["key"], expected_day=day, expected_revision=revision,
                                   request_payload=[account, direction, form])
            if modal_request(request):
                return render_saved(selection, tab, saved, modal=True)
            query = page_query(request.scope["query_string"].decode())
            return RedirectResponse("/settings" + ("?" + query if query else "") + "#last-edit", status_code=303)
        except ConflictError as error:
            return conflict_response(request, selection, tab, str(error), form)
        except NotFoundError as error:
            return error_page_response(request, str(error), 404)
        except (FormError, StoreError) as error:
            return error_page_response(request, str(error), 422)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

    @app.api_route("/edit/subscription/{mode}/{selected}", methods=["GET", "POST"])
    @app.api_route("/edit/subscription/{mode}/{selected}/{renewal}", methods=["GET", "POST"])
    async def subscription_edit(request: Request, mode: str, selected: str, renewal: str | None = None):
        tab = "/subscriptions"
        if mode not in web_subscriptions.TITLES or (mode == "new") != (selected == "new") or (
                renewal is not None and mode != "billing"):
            return error_page_response(request, "対象が見つかりません。", 404)
        target = f"subscription/{mode}/{selected}" + (f"/{renewal}" if renewal else "")
        try:
            selection = parse_selection(request.scope["query_string"])
            row_id = None if mode == "new" else integer(selected, "対象が見つかりません。", signed=True)
            renewal_on = day_value(renewal) if renewal else None
        except (FormError, ValueError):
            return error_page_response(request, "表示条件の指定が無効です。", 400)

        day = today if today is not None else datetime.now(TOKYO).date()
        try:
            data = load_planner_data(db_path, today=day)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)
        sub = data.subscriptions.get(row_id)
        if row_id is not None and sub is None:
            return error_page_response(request, "対象が見つかりません。", 404)
        selection = available_selection(data, day, selection)
        url = selection_url(*selection, tab)
        form = None

        def render(*, summary=None, message=None, status=200):
            values = form
            if values is None:
                initial_renewal = renewal_on
                if mode == "billing" and initial_renewal is None:
                    initial_renewal = web_subscriptions.next_renewal(sub, day)
                existing = next((row for row in data.billing if row.subscription_id == row_id
                                 and row.renewal_on == initial_renewal), None)
                values = web_subscriptions.form_values(sub, mode, day,
                                                      renewal_on=initial_renewal, existing=existing)
                values.update(snapshot=f"{day}:{data.revision}", key=uuid4().hex)
            options = ()
            if mode == "billing" and summary is None:
                options = [
                    (flow.id, flow.actual_on or flow.forecast_on, flow_label(data, flow),
                     flow.forecast_yen if flow.actual_state == "pending" else flow.actual_yen, flow.actual_state)
                    for flow in web_subscriptions.card_flows(data, sub).values()
                ]
                options.sort(key=lambda option: (option[1], option[0]), reverse=True)
            context = dict(subscription_open=True, sub=sub, subscription_mode=mode, title=web_subscriptions.TITLES[mode],
                           labels=web_subscriptions.LABELS, cadences=web_subscriptions.CADENCES,
                           cards=web_subscriptions.card_options(data), options=options,
                           fixed_renewal=renewal_on, form=values, summary=summary, message=message,
                           token=confirmation_token(target, values) if summary else None,
                           selection=url, action="/edit/" + target + edit_suffix(url))
            if modal_request(request):
                return editor_fragment("subscription_editor.html", context, status=status)
            return render_planner(data, day, selection, tab=tab, status=status, extra=context)

        def build(snapshot):
            current = snapshot.subscriptions.get(row_id)
            if row_id is not None and current is None:
                raise ConflictError()
            return web_subscriptions.subscription_changes(snapshot, current, mode, form, selected=renewal_on)

        try:
            if request.method == "GET":
                require_current_modal(request, data, day)
                return render()
            form = await read_form(request, web_subscriptions.FIELDS)
            step = form.pop("step", "preview")
            token = form.pop("confirmed", "")
            expected_day, expected_revision = snapshot_values(form)
            if step in {"preview", "back"}:
                if (expected_day, expected_revision) != (day, data.revision):
                    raise ConflictError()
                if step == "back":
                    return render()
                changes, summary = build(data)
                return render(summary=summary) if changes else render(message="変更はありません。")
            if step != "save":
                raise FormError("操作が無効です。")
            if not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(
                token, confirmation_token(target, form)
            ):
                raise ConflictError()

            def changes(connection):
                try:
                    proposed, _ = build(read_planner_data(connection))
                except FormError as error:
                    raise StoreError(str(error)) from None
                if not proposed:
                    raise ConflictError()
                return proposed

            saved = save_operation("subscription-" + mode, changes, path=db_path, today=today,
                                   before_write=ensure_daily, with_connection=True,
                                   request_key=form["key"], expected_day=expected_day,
                                   expected_revision=expected_revision, request_payload=[target, form])
            if modal_request(request):
                return render_saved(selection, tab, saved, modal=True)
            return RedirectResponse(url + "#last-edit", status_code=303)
        except ConflictError as error:
            return conflict_response(request, selection, tab, str(error), form)
        except (FormError, StoreError) as error:
            return render(message=str(error), status=422)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

    @app.api_route("/edit/master/{family}/{selected}", methods=["GET", "POST"])
    async def master_edit(request: Request, family: str, selected: str):
        if family not in {"account", "item"}:
            return error_page_response(request, "対象が見つかりません。", 404)
        try:
            selection = parse_selection(request.scope["query_string"])
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        if selected == "new" and family == "account":
            row_id = None
        else:
            try:
                row_id = integer(selected, "対象が見つかりません。", signed=True)
            except FormError as error:
                return error_page_response(request, str(error), 404)

        day = today if today is not None else datetime.now(TOKYO).date()
        tab = "/settings"
        target = f"master/{family}/{selected}"
        form = None
        try:
            data = load_planner_data(db_path, today=day)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)
        names = data.account_names if family == "account" else data.item_names
        selected_view = available_selection(data, day, selection)
        url = selection_url(*selected_view, tab)

        def render(*, review=None, token=None, message=None, status=200):
            context = dict(master_open=True, family=family, row_id=row_id, review=review, token=token,
                           master_message=message, data=data, selection=url, suffix=edit_suffix(url),
                           action="/edit/" + target + edit_suffix(url),
                           form=form if form is not None else web_master.form_values(data, day, family, row_id))
            if modal_request(request):
                return editor_fragment("master_editor.html", context, status=status)
            return render_planner(data, day, selected_view, tab=tab, status=status, extra=context)

        def review_edit(snapshot_data):
            snapshot_names = snapshot_data.account_names if family == "account" else snapshot_data.item_names
            if row_id is not None and row_id not in snapshot_names:
                raise ConflictError()
            return web_master.review_edit(whole(snapshot_data), day, family, row_id, form)

        try:
            if request.method == "GET":
                require_current_modal(request, data, day)
                if row_id is not None and row_id not in names:
                    return error_page_response(request, "対象が見つかりません。", 404)
                return render()

            form = await read_form(request, web_master.FIELDS)
            step = form.pop("step", "preview")
            token = form.pop("confirmed", "")
            reviewed = form.pop("review", "")
            expected_day, revision = snapshot_values(form)
            current_snapshot = (expected_day, revision) == (day, data.revision)
            if step == "back":
                if not current_snapshot:
                    raise ConflictError()
                return render()
            if step == "preview" and current_snapshot:
                review = review_edit(data)
                if review.blockers:
                    return render(review=review, status=422)
                if review.change is None:
                    return render(message="変更はありません。")
                if review.needs_confirmation:
                    form["review"] = web_master.fingerprint(review)
                    return render(review=review, token=confirmation_token(target, form))
            elif step == "save":
                if (not re.fullmatch(r"[0-9a-f]{64}", reviewed)
                        or not re.fullmatch(r"[0-9a-f]{64}", token)
                        or not hmac.compare_digest(token, confirmation_token(target, form | {"review": reviewed}))):
                    raise ConflictError()
            elif step != "preview":
                raise FormError("操作が無効です。")

            def changes(connection):
                try:
                    review = review_edit(read_planner_data(connection))
                except FormError as error:
                    raise StoreError(str(error)) from None
                if review.change is None or review.blockers:
                    raise ConflictError()
                if step == "save":
                    if web_master.fingerprint(review) != reviewed:
                        raise ConflictError()
                elif review.needs_confirmation:
                    raise ConflictError()
                return [review.change]

            saved = save_operation("master-" + family, changes, path=db_path, today=today,
                                   before_write=ensure_daily,
                                   request_key=form["key"], expected_day=expected_day,
                                   expected_revision=revision, with_connection=True,
                                   request_payload=[target, step, reviewed, form])
            if modal_request(request):
                return render_saved(selection, tab, saved, modal=True)
            return RedirectResponse(url + "#last-edit", status_code=303)
        except ConflictError:
            return conflict_response(request, selection, tab, "設定または業務日が変わりました。", form)
        except (FormError, StoreError) as error:
            return render(message=str(error), status=422)
        except OverflowError:
            return render(message="変更後の残高・合計が計算できる範囲を超えます。", status=422)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

    @app.api_route("/edit/undo/{revision}", methods=["GET", "POST"])
    async def undo_edit(request: Request, revision: str):
        try:
            selection = parse_selection(request.scope["query_string"])
            revision = integer(revision, "取消対象の版が無効です。")
        except (FormError, ValueError):
            return error_page_response(request, "取消対象または表示条件の指定が無効です。", 400)
        tab = edit_tab(request.scope["query_string"])
        target = f"undo/{revision}"
        business_day = today if today is not None else datetime.now(TOKYO).date()
        try:
            if request.method == "POST":
                form = await read_form(request)
                token = form.pop("confirmed", "")
                day, confirmed_revision = snapshot_values(form)
                if (form.keys() != {"snapshot", "key"} or confirmed_revision != revision
                        or not re.fullmatch(r"[0-9a-f]{64}", token)
                        or not hmac.compare_digest(token, confirmation_token(target, form))):
                    raise ConflictError("取消内容を確認してから実行してください。")
                saved = undo_operation(path=db_path, request_key=form["key"], expected_day=day,
                               expected_revision=revision, today=today, before_write=ensure_daily)
                if modal_request(request):
                    return render_saved(selection, tab, saved, modal=True, undone=True)
                current = load_planner_data(db_path, today=business_day)
                return RedirectResponse(selection_url(*available_selection(
                    current, business_day, selection), tab) + "#undo-complete", status_code=303)

            preview = preview_undo(db_path, today=business_day, expected_revision=revision)
            data = preview.current_data
            require_current_modal(request, data, business_day)
            month, account, span, days = selection
            first, last = month_bounds(data, business_day)
            if (month is not None and not first <= month <= last
                    or account is not None and account not in data.account_names):
                return error_page_response(request, "表示条件の指定が無効です。", 400)
            url = selection_url(month or min(business_day.replace(day=1), last), account, span, days, tab)
            form = dict(snapshot=f"{business_day}:{revision}", key=uuid4().hex)
            context = dict(
                **undo_context(preview), today=business_day, selection=url, form=form,
                action="/edit/" + target + edit_suffix(url), token=confirmation_token(target, form),
            )
            if modal_request(request):
                return editor_fragment("undo.html", context)
            return HTMLResponse(undo_template.render(**context))
        except ConflictError as error:
            return error_page_response(request, str(error), 409)
        except (FormError, StoreError) as error:
            return error_page_response(request, str(error), 422)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

    @app.get("/edit/recurrences")
    async def recurrence_list(request: Request):
        try:
            parse_selection(request.scope["query_string"])
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        query = page_query(request.url.query)
        return RedirectResponse("/recurrences" + ("?" + query if query else ""), status_code=303)

    @app.api_route("/edit/recurrences/{target}", methods=["GET", "POST"])
    async def recurrence_edit(request: Request, target: str):
        try:
            selection = parse_selection(request.scope["query_string"])
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        tab = edit_tab(request.scope["query_string"], default="/recurrences")
        suffix = "?" + request.url.query if request.url.query else ""
        if target == "new":
            operation, schedule_id = target, None
        else:
            id_text, _, operation = target.partition(":")
            operation = operation or "revise"
            if operation not in {"revise", "end", "past"}:
                return error_page_response(request, "対象が見つかりません。", 404)
            try:
                schedule_id = integer(id_text, "対象が見つかりません。", signed=True)
            except FormError as error:
                return error_page_response(request, str(error), 404)

        business_day = today if today is not None else datetime.now(TOKYO).date()
        action = "/edit/recurrences/" + target + suffix
        token_target = "recurrences/" + target
        form = None
        try:
            data = load_planner_data(db_path, today=business_day)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

        def render(*, preview=None, token=None, affected=(), status=200, message=None):
            context = web_recurrences.form_context(data, business_day, operation, schedule_id, form)
            rows = [(link[1], row) for row in data.flows
                    if (link := data.flow_occurrences.get(row.id)) and link[0] == schedule_id]
            url = selection_url(*available_selection(data, business_day, selection), tab)
            context = dict(
                recurrence_open=True,
                **context, action=action, operation=operation, schedule_id=schedule_id, rows=rows,
                title=RECURRENCE_OPERATIONS[operation], message=message, status=status,
                preview=preview, token=token, affected=affected,
                requires_separate=preview and web_recurrences.requires_separate(preview, form),
                counts=web_recurrences.effect_counts(preview.effects) if preview else {},
                tab=tab, data=data, selection=url, suffix=edit_suffix(url),
                recurrence_suffix=edit_suffix(url, default_tab="/recurrences"),
            )
            if modal_request(request):
                return editor_fragment("recurrence_editor.html", context, status=status)
            return render_planner(data, business_day, available_selection(data, business_day, selection),
                                  tab=tab, status=status, extra=context)

        def build(snapshot_data):
            if schedule_id is not None and schedule_id not in paying(snapshot_data):
                raise NotFoundError()
            return web_recurrences.build_preview(whole(snapshot_data), business_day, operation, schedule_id, form)

        try:
            if request.method == "GET":
                require_current_modal(request, data, business_day)
                if schedule_id is not None and schedule_id not in paying(data):
                    raise NotFoundError()
                return render()

            form = await read_form(request, web_recurrences.FIELDS)
            step = form.pop("step", "preview")
            token = form.pop("confirmed", "")
            expected_day, expected_revision = snapshot_values(form)
            if step == "save":
                if not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(
                    token, confirmation_token(token_target, form)
                ):
                    raise ConflictError("変更内容を確認してから保存してください。")

                def changes(connection):
                    current = read_planner_data(connection)
                    preview = build(current)
                    if web_recurrences.requires_separate(preview, form):
                        raise ConflictError("別の契約として保存するか確認してください。")
                    affected = check_calculable(current, business_day, preview.changes, plan_end=preview.plan_end)
                    if web_recurrences.fingerprint(preview, affected) != form["fingerprint"]:
                        raise ConflictError("確認後に対象の回が変わりました。再確認してください。")
                    return preview.changes

                saved = save_operation("recurrence-" + operation, changes, path=db_path,
                               request_key=form["key"], today=today, before_write=ensure_daily,
                               expected_day=expected_day,
                               expected_revision=expected_revision, request_payload=[token_target, form],
                               with_connection=True)
                if modal_request(request):
                    return render_saved(selection, tab, saved, modal=True)
                current = load_planner_data(db_path, today=business_day)
                return RedirectResponse(selection_url(*available_selection(
                    current, business_day, selection), tab) + "#last-edit", status_code=303)

            form.pop("fingerprint", None)
            separate = form.pop("separate", None)
            if (expected_day, expected_revision) != (business_day, data.revision):
                raise ConflictError("業務日またはデータが変わりました。画面全体を再読み込みしてください。")
            if schedule_id is not None and schedule_id not in paying(data):
                raise NotFoundError()
            if step in {"options", "back"}:
                return render()
            if step not in {"preview", "separate"}:
                raise FormError("操作が無効です。")
            preview = build(data)
            if step == "separate":
                if separate != "1" or not (preview.duplicates or preview.overlaps):
                    raise FormError("別の契約として登録する場合は、確認欄を選択してください。")
                form["separate"] = separate
            blocked = web_recurrences.requires_separate(preview, form)
            affected = check_calculable(whole(data), business_day, preview.changes,
                                        plan_end=preview.plan_end) if preview.changes and not blocked else ()
            form["fingerprint"] = web_recurrences.fingerprint(preview, affected)
            return render(preview=preview, affected=affected, token=confirmation_token(token_target, form))
        except NotFoundError as error:
            return error_page_response(request, str(error), 404)
        except ConflictError as error:
            return conflict_response(request, selection, tab, str(error), form,
                                     current=(business_day, data))
        except (FormError, StoreError) as error:
            return render(status=422, message=str(error))
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

    def cell_detail(request, target):
        kind, _, value = target.removeprefix("cell:").partition(":")
        on, _, account_text = value.partition(":")
        business_day = today if today is not None else datetime.now(TOKYO).date()
        try:
            day = day_value(on)
            selection = parse_selection(request.scope["query_string"])
            account_id = integer(account_text, "口座の指定が無効です。", signed=True) if kind == "balance" else None
            if kind not in {*KINDS, "balance"} or (kind != "balance" and account_text):
                raise ValueError()
        except (FormError, ValueError):
            return error_page_response(request, "セルの指定が無効です。", 400)
        try:
            data = load_planner_data(db_path, today=business_day)
            require_current_modal(request, data, business_day)
            first, _ = month_bounds(data, business_day)
            if not first <= day <= data.plan_end:
                return error_page_response(request, "指定された日は計画範囲外です。", 404)

            url = selection_url(*available_selection(data, business_day, selection), "/daily")
            context = dict(day=day, today=business_day, selection=url, suffix=edit_suffix(url))
            if kind == "balance":
                account = next((item for item in data.accounts if item.id == account_id), None)
                if account is None:
                    return error_page_response(request, "指定された口座がありません。", 404)
                previous_day = day - timedelta(days=1) if day > date.min else day
                plan = calculate(data.accounts, data.flows, data.adjustments, today=business_day,
                                 display_start=previous_day, plan_end=day)
                cell = plan.cells[day][account_id]
                if cell.balance.status == "outside":
                    return error_page_response(request, "口座の有効期間外です。", 404)
                previous = plan.cells[previous_day][account_id].balance if previous_day < day else None
                flows = {flow.id: flow for flow in data.flows}
                context.update(title=f"{day} {data.account_names[account_id]}の日末残高",
                               account=account, balance=cell, previous=previous,
                               opening=account.opening_yen if account.opening_on == day else None,
                               legs=[(leg.flow_id, flow_label(data, flows[leg.flow_id]), leg.yen)
                                     for leg in cell.legs])
                flow_ids = {leg.flow_id for leg in cell.legs}
            else:
                month = day.replace(day=1)
                plan = calculate(data.accounts, data.flows, data.adjustments, today=business_day,
                                 display_start=month, plan_end=day)
                row = build_month_view(data, plan, month, business_day, "all")["rows"][-1]
                entries = row["entries"][kind]
                context.update(title=f"{day} {KINDS[kind]}の内訳", entries=entries)
                flow_ids = {entry["id"] for entry in entries}
            context.update(billing_details=web_subscriptions.billing_details(data, flow_ids=flow_ids), data=data)
            if modal_request(request):
                return editor_fragment("cell_detail.html", context)
            return HTMLResponse(templates.get_template("cell_detail.html").render(**context))
        except ConflictError as error:
            return error_page_response(request, str(error), 409)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)

    @app.api_route("/edit/{target}", methods=["GET", "POST"])
    async def edit_row(request: Request, target: str):
        if target.startswith("cell:"):
            if request.method != "GET":
                return Response(status_code=405, headers={"Allow": "GET"})
            return cell_detail(request, target)
        mode = {"new": "new", "transfer": "new", "bulk": "bulk",
                "excluded": "excluded", "item": "item"}.get(target)
        if re.fullmatch(r"balance(?::-?[0-9]{1,19}(?::[0-9]{4}-[0-9]{2}-[0-9]{2})?)?|opening:-?[0-9]{1,19}", target):
            mode = target.partition(":")[0]
        prefill = re.fullmatch(r"transfer:(-?[0-9]{1,19})?:(-?[0-9]{1,19}):([0-9]{4}-[0-9]{2}-[0-9]{2}):([0-9]{1,19})", target)
        cell_new = re.fullmatch(r"new:(income|expense|transfer):([0-9]{4}-[0-9]{2}-[0-9]{2})", target)
        if prefill or cell_new:
            mode = "new"
        is_balance = mode in {"balance", "opening"}
        row_id = None
        if mode is None:
            try:
                row_id = integer(target, "対象が見つかりません。", signed=True)
            except FormError as error:
                return error_page_response(request, str(error), 404)
            mode = "row"
        try:
            selection = parse_selection(request.scope["query_string"])
        except ValueError:
            return error_page_response(request, "表示条件の指定が無効です。", 400)
        tab = "/settings" if mode in {"item", "excluded"} else edit_tab(request.scope["query_string"])
        hx = request.headers.get("HX-Request") == "true"
        business_day = today if today is not None else datetime.now(TOKYO).date()
        try:
            data = load_planner_data(db_path, today=business_day)
        except DatabaseError as error:
            return error_page_response(request, str(error), 503)
        requested, account, _, _ = selection
        first, last = month_bounds(data, business_day)
        snapshot = f"{business_day}:{data.revision}"
        stale_link = hx and request.headers.get("X-Planner-Snapshot", snapshot) != snapshot
        if request.method == "GET" and not stale_link:
            if requested is not None and not first <= requested <= last:
                return error_page_response(request, "指定された月は計画範囲外です。", 400)
            if account is not None and account not in data.account_names:
                return error_page_response(request, "指定された口座がありません。", 400)
        selection = available_selection(data, business_day, selection)
        edit_path = "/edit/" + target
        form = None
        flow = next((row for row in data.flows if row.id == row_id), None) if mode == "row" else None

        def render_editor(*, status=200, message=None, confirmation=None):
            month, account, span, days = selection
            if is_balance:
                context = balance_context(data, business_day, mode, target, form)
            else:
                context = context_for(data, business_day, mode, flow, form,
                                      preferred_day=month if requested and month != business_day.replace(day=1) else None)
            if flow is not None:
                details = web_subscriptions.billing_details(data, flow_ids={flow.id})
                context.update(billing_detail=details.get(flow.id), data=data)
            if cell_new and form is None:
                kind, on = cell_new.groups()
                context["values"].update(kind=kind, forecast_on=on, actual_on=str(min(day_value(on), business_day)))
                context["option_day"] = on
            if (target == "transfer" or prefill) and form is None:
                context["values"]["kind"] = "transfer"
                if prefill:
                    source, destination, on, amount = prefill.groups()
                    context["values"].update(account_id=source or "", to_account_id=destination,
                                             forecast_on=on, forecast_yen=amount)
                    context["option_day"] = on
            url = selection_url(month, account, span, days, tab)
            context.update(tab=tab, edit_path=edit_path, edit_url=edit_path + edit_suffix(url),
                           suffix=edit_suffix(url), selection=url, message=message,
                           recurrence_suffix=edit_suffix(url, default_tab="/recurrences"),
                           confirmation=confirmation,
                           show_submitted=status == 422 and form is not None)
            if hx:
                return HTMLResponse(editor_template.render(modal=modal_request(request), **context), status_code=status,
                                    headers={"X-Planner-Snapshot": snapshot, "X-Planner-Editor": "true",
                                             "X-Planner-Selection": url})
            return render_planner(data, business_day, selection, tab=tab, edit=context, status=status)

        try:
            if request.method == "GET":
                if stale_link:
                    raise ConflictError()
                require_flow(mode, flow)
                if prefill or cell_new:
                    day_value(prefill[3] if prefill else cell_new[2])
                return render_editor()

            form = await read_form(request)
            step = form.pop("step", "preview")
            token = form.pop("confirmed", "")
            expected_day, expected_revision = snapshot_values(form)
            quick = step == "preview" and form.get("op") == "save_plan"
            if quick:
                form["op"] = "plan"
            if step == "save" or quick:
                if not quick and (not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(
                    token, confirmation_token(target, form)
                )):
                    raise ConflictError()

                def changes():
                    # Bind the initial read to the snapshot checked inside the write transaction.
                    if form["snapshot"] != snapshot:
                        raise ConflictError()
                    require_flow(mode, flow)
                    try:
                        if is_balance:
                            if quick:
                                raise FormError("操作が無効です。")
                            return [balance_changes(data, business_day, mode, form)[0]]
                        proposed = build_changes(data, business_day, mode, flow, form)[0]
                        if not proposed:
                            raise NoPlanChanges()
                        if quick and (
                            not can_save_plan_directly(business_day, flow, proposed,
                                                       cell_new.groups() if cell_new else None)
                            or check_calculable(data, business_day, proposed)
                        ):
                            raise ConfirmationRequired()
                    except FormError as error:
                        # Keep input errors distinct from database errors in the store.
                        raise StoreError(str(error)) from None
                    return proposed

                operation = ("balance-" if is_balance else "row-") + form.get("op", "")
                try:
                    saved = save_operation(operation, changes, path=db_path, request_key=form["key"],
                                           today=today, before_write=ensure_daily, expected_day=expected_day, expected_revision=expected_revision,
                                           request_payload=[target, "quick", form] if quick else [target, form])
                except ConfirmationRequired:
                    pass
                else:
                    if not hx:
                        return RedirectResponse(selection_url(*selection, tab) + "#last-edit", status_code=303)
                    try:
                        response = render_saved(selection, tab, saved, modal=modal_request(request))
                        if response.status_code == 200:
                            return response
                    except Exception:
                        pass
                    return render_editor(status=503, message="保存しました。一覧を再表示して確認してください。")

            if form["snapshot"] != snapshot or (
                flow is not None and form.get("version") != str(data.flow_metadata[flow.id][0])
            ):
                raise ConflictError()
            require_flow(mode, flow)
            if step in {"options", "back"}:
                return render_editor()
            if step != "preview":
                raise FormError("操作が無効です。")
            details = {}
            if is_balance:
                change, summary, details = balance_changes(data, business_day, mode, form)
                proposed = apply_balance_change(data, change)
                resolved = None
                if change.table == "balance_adjustments" and change.values is not None:
                    resolved = change.values["account_id"], change.values["on_date"]
                affected = check_calculable(data, business_day, [change], proposed=proposed,
                                            resolved_observation=resolved)
                title = BALANCE_OPERATIONS[form["op"]]
            else:
                changes, summary = build_changes(data, business_day, mode, flow, form)
                if not changes:
                    raise NoPlanChanges()
                affected = check_calculable(data, business_day, changes)
                title = OPERATIONS[form["op"]]
            previous = summary.pop(0) if summary[0][2] == "変更前" else None
            amounts = [amount for _, _, _, amount in summary if amount is not None]
            if mode == "new" and form["op"] == "plan":
                title = "予定の登録"
            return render_editor(confirmation=dict(
                token=confirmation_token(target, form), title=title, previous=previous,
                rows=summary, total=sum(amounts) if amounts and not is_balance else None,
                affected=affected, balance=details,
            ))
        except NoPlanChanges:
            return render_editor(message="変更はありません")
        except ConflictError:
            supplied = (form or {}).get("snapshot") or request.headers.get("X-Planner-Snapshot", "")
            previous_day, _, previous_revision = supplied.partition(":")
            message = "業務日またはデータが変わりました。"
            if previous_day and previous_day != str(business_day):
                message = "業務日が変わりました。"
            elif previous_revision and previous_revision != str(data.revision):
                message = "データの版が変わりました。"
            return conflict_response(request, selection, tab, message, form, current=(business_day, data))
        except NotFoundError as error:
            return render_editor(status=404, message=str(error))
        except (FormError, StoreError) as error:
            return render_editor(status=422, message=str(error))
        except DatabaseError as error:
            return render_editor(status=503, message=str(error))

    return app


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, "引数が無効です。\n")


def main(argv=None):
    parser = _Parser(description="資金計画の画面を起動する")
    parser.add_argument("--db", default=DEFAULT_DB, metavar="PATH")
    parser.add_argument("--port", type=int)
    parser.add_argument("--today", metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    if args.port is None:
        args.port = DEFAULT_PORT
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    try:
        today = date.fromisoformat(args.today) if args.today is not None else None
        if today is not None and today.isoformat() != args.today:
            raise ValueError
    except ValueError:
        parser.error("invalid date")

    try:
        if not Path(args.db).expanduser().exists():
            with open_database(args.db, today=today):
                pass
        uvicorn.run(
            create_app(args.db, port=args.port, today=today),
            host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False,
            ws="none", log_config=None, log_level="critical",
        )
    except (Exception, SystemExit):
        print("画面のサーバーを起動または実行できませんでした。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

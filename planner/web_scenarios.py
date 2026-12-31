"""Pages that try conditions and put the result next to the plan. They work without JavaScript."""

from datetime import date, timedelta
import hmac
import re

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .db import DatabaseError, open_readonly
from .loading import read_planner_data, shown
from .scenarios import ScenarioChange, compare, delete_scenario, last_restore, read_scenarios, save_scenario
from .store import ConflictError, NotFoundError, StoreError
from .web_edit import FormError, plain_number
from .web_view import balance_text

PATH = "/scenarios"
FIELDS = {"action", "version", "token", "name", "index", "item", "start", "end", "mode", "yen",
          "label", "flow_kind", "account", "cadence", "new_start"}
CADENCES = {"once": "1回だけ", "monthly": "毎月", "yearly": "毎年"}
CHANGED = "開いた後に試算が変わりました。試算を開き直してください。"


def _day(form, key, label, optional=False):
    text = form.get(key, "").strip()
    if not text and optional:
        return None
    try:
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", text):
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        raise FormError(f"{label}を日付で入れてください。") from None


def _yen(form, *, zero=False):
    text = plain_number(form.get("yen", ""))
    if not re.fullmatch(r"[0-9]{1,12}", text) or (not zero and int(text) == 0):
        raise FormError(f"金額を{'0' if zero else '1'}以上の整数で入れてください。")
    return int(text)


def _choice(form, key, choices, label):
    value = form.get(key, "")
    if value not in {str(choice) for choice in choices}:
        raise FormError(f"{label}を選んでください。")
    return value


def _period(form, start="start"):
    first, last = _day(form, start, "開始日"), _day(form, "end", "終了日", optional=True)
    if last and last < first:
        raise FormError("終了日は開始日以後にしてください。")
    return first, last


def _added(form, start="start", *, flow_kind=None, cadence=None):
    first, last = _period(form, start)
    name = form.get("label", "").strip()
    if not name or len(name) > 100:
        raise FormError("内容を100文字以内で入れてください。")
    return ScenarioChange(
        "add", first, last, name=name, amount_yen=_yen(form),
        flow_kind=flow_kind or _choice(form, "flow_kind", ("income", "expense"), "収入か支出か"),
        account_id=int(form["account"]), cadence=cadence or _choice(form, "cadence", CADENCES, "回数"))


def edited(form, changes, data):
    """The conditions after one form of the page."""
    action = form.get("action")
    if action == "remove":
        index = form.get("index", "")
        if index not in {str(number) for number in range(len(changes))}:
            raise FormError("外す条件を選び直してください。")
        return changes[:int(index)] + changes[int(index) + 1:]
    if action in ("amount", "stop", "job"):
        item = int(_choice(form, "item", data.item_metadata, "項目"))
    if action in ("add", "job"):
        _choice(form, "account", data.account_names, "口座")
    if action == "stop":
        return (*changes, ScenarioChange("stop", *_period(form), item_id=item))
    if action == "amount":
        mode = _choice(form, "mode", ("set", "up", "down"), "変え方")
        yen = _yen(form, zero=mode == "set")
        return (*changes, ScenarioChange("amount", *_period(form), item_id=item,
                                         mode="set" if mode == "set" else "delta",
                                         value=-yen if mode == "down" else yen))
    if action == "add":
        return (*changes, _added(form))
    if action == "job":
        return (*changes, ScenarioChange("stop", _day(form, "start", "今の給与を停止する日"), item_id=item),
                _added(form, "new_start", flow_kind="income", cadence="monthly"))
    raise FormError("操作を選び直してください。")


def describe(change, data):
    period = f"{change.start_on} から" + (f" {change.end_on} まで" if change.end_on else "")
    if change.kind == "add":
        what = "収入" if change.flow_kind == "income" else "支出"
        if change.cadence == "once":
            period = str(change.start_on)
        return (f"{what}「{change.name}」を追加：{change.amount_yen:,}円・{CADENCES[change.cadence]}・"
                f"{data.account_names[change.account_id]}・{period}")
    item = data.item_names.get(change.item_id, "予定")
    if change.kind == "stop":
        return f"「{item}」を停止：{period}"
    if change.mode == "set":
        return f"「{item}」を {change.value:,}円にする：{period}"
    return f"「{item}」を {abs(change.value):,}円{'増やす' if change.value >= 0 else '減らす'}：{period}"


def comparison_rows(result, data):
    """Rows of (label, plan, scenario, difference, whether the scenario is short)."""
    plan, other = result["plan"], result["scenario"]

    def known(side, text):
        """Never say that nothing is short while a balance is unknown."""
        names = "、".join(side["undecided"])
        if names:
            return f"{text}（残高不明で調べきれない口座：{names}）" if text else f"調べきれません（残高不明：{names}）"
        return text or "なし"

    def short(side):
        return known(side, "、".join(f"{run['start']} {run['name']} {run['first_yen']:,}円不足" for run in side["short"]))

    def difference(first, second):
        if first.status != "known" or second.status != "known":
            return ""
        return f"{second.yen - first.yen:+,}" if second.yen != first.yen else "0"

    rows = [("最初の不足", short(plan), short(other), "", bool(other["short"]))]
    for key, name in [("total", "生活資金合計"), *data.account_names.items()]:
        first, second = plan["lowest"].get(key), other["lowest"].get(key)
        if first and second:
            rows.append((f"最低残高・{name}", *(balance_text(balance) + (f"（{day}）" if day else "") for day, balance in (first, second)),
                         difference(first[1], second[1]),
                         second[1].status == "known" and second[1].yen < 0))
    for year, first in plan["year_ends"].items():
        second = other["year_ends"][year]
        rows.append((f"{year}年末・生活資金合計", balance_text(first), balance_text(second), difference(first, second),
                     second.status == "known" and second.yen < 0))
    for key, name in (("income", "収入の合計"), ("expense", "支出の合計")):
        gap = other[key] - plan[key]
        rows.append((name, f"{plan[key]:,}", f"{other[key]:,}", f"{gap:+,}" if gap else "0", False))
    return rows


def register(app, db_path, template, today, read_form, confirmation_token, error_page):
    def load(day):
        # One transaction, so that the plan and the conditions belong together.
        with open_readonly(db_path, today=day) as connection:
            return shown(read_planner_data(connection), db_path, day), read_scenarios(connection), last_restore(connection)

    def show(day, id_=None, *, form=None, error=None, status=200, token=None):
        data, scenarios, restored = load(day)
        selected = next((scenario for scenario in scenarios if scenario.id == id_), None)
        if id_ is not None and selected is None:
            raise NotFoundError()
        rows, counts, problem = [], [], None
        if selected:
            try:
                result = compare(data, selected.changes, day)
                counts = result["counts"]
                rows = comparison_rows(result, data) if result["plan"] else []
            except StoreError as failure:
                problem = str(failure)
        return HTMLResponse(template.render(
            data=data, scenarios=scenarios, restored=restored, selected=selected, rows=rows, problem=problem, cadences=CADENCES,
            changes=[(describe(change, data), counts[index] if counts else None)
                     for index, change in enumerate(selected.changes)] if selected else [],
            items=[(key, data.item_names[key], kind) for key, (kind, *_) in data.item_metadata.items()],
            outside=[data.account_names[account.id] for account in data.accounts if not account.planning],
            tomorrow=day + timedelta(days=1), form=form or {}, error=error, token=token), status_code=status)

    def answer(request, action):
        try:
            return action()
        except NotFoundError:
            return error_page(request, "指定された試算がありません。", 404)
        except ConflictError:
            return error_page(request, CHANGED, 409)
        except DatabaseError as error:
            return error_page(request, str(error), 503)

    @app.get(PATH)
    async def scenario_list(request: Request):
        return answer(request, lambda: show(today()))

    @app.get(PATH + "/{id_}")
    async def scenario_page(request: Request, id_: int):
        return answer(request, lambda: show(today(), id_))

    @app.post("/edit/scenario/new")
    async def scenario_new(request: Request):
        return await change(request, None)

    @app.post("/edit/scenario/{id_}")
    async def scenario_change(request: Request, id_: int):
        return await change(request, id_)

    async def change(request, id_):
        day = today()
        form = {}
        try:
            if request.scope["query_string"]:
                raise FormError("クエリが無効です。")
            form = await read_form(request, FIELDS)
            if id_ is None:
                saved = save_scenario(db_path, form.get("name", ""), (), today=day,
                                      restored=form.get("version", "0"))
                return RedirectResponse(f"{PATH}/{saved}", status_code=303)
            data, scenarios, _ = load(day)
            selected = next((scenario for scenario in scenarios if scenario.id == id_), None)
            if selected is None:
                raise NotFoundError()
            if form.get("version") != str(selected.version):
                raise ConflictError()
            if form.get("action") == "delete":
                token = confirmation_token(f"scenario:{id_}", {"version": form["version"]})
                if "token" not in form:
                    return show(day, id_, token=token)
                if not hmac.compare_digest(form["token"].encode(), token.encode()):
                    return error_page(request, "送信元を確認できません。試算を開き直してください。", 403)
                delete_scenario(db_path, id_, selected.version, today=day)
                return RedirectResponse(PATH, status_code=303)
            if form.get("action") == "rename":
                name, changes = form.get("name", ""), selected.changes
            else:
                name, changes = selected.name, edited(form, selected.changes, data)
            save_scenario(db_path, name, changes, memo=selected.memo, id_=id_, version=selected.version, today=day)
            return RedirectResponse(f"{PATH}/{id_}", status_code=303)
        except (NotFoundError, ConflictError) as error:
            failure = error
        except (FormError, StoreError) as error:
            message = str(error)
            return answer(request, lambda: show(day, id_, form=form, error=message, status=422))
        except DatabaseError as error:
            failure = error

        def fail():
            raise failure
        return answer(request, fail)

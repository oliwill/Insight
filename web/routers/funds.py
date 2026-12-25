"""资金管理页面。演示路由只使用固定示例，绝不访问用户的账户。"""
import json
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from web import db, funds
from web.deps import get_current_user
from web.simulation import render_simulation, simulation_policy
from web.templates import templates

router = APIRouter(prefix="/funds")
PRIVATE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer", "Content-Security-Policy":
           "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"}


def _json(value, status=200):
    return Response(funds.encode(value), status_code=status, media_type="application/json", headers=PRIVATE)


def _result(fn, *args):
    try:
        return _json(fn(*args))
    except funds.Conflict as exc:
        return _json({"detail": str(exc)}, 409)
    except (ValueError, ArithmeticError) as exc:
        return _json({"detail": str(exc)}, 422)


def _viewer(request: Request):
    """只读凭据只用于读取和试算，不能作为网站 session。"""
    auth = request.headers.get("authorization")
    if not auth:
        return get_current_user(request)
    if auth.startswith("Bearer "):
        digest = sha256(auth[7:].encode()).hexdigest()
        with closing(db.get_conn()) as conn:
            user = conn.execute("SELECT user_id AS id FROM fund_read_tokens "
                                "WHERE digest=? AND expires_at>?",
                                (digest, funds.now().isoformat())).fetchone()
        if user:
            return user
    raise HTTPException(403, "只读授权无效或已到期")


async def _payload(request: Request):
    # 自定义头使跨站表单不能触发写入。拒绝错误来源及越界的文件。
    if (request.headers.get("x-insight") != "funds"
            or request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")
            or request.headers.get("content-type", "").split(";")[0] != "application/json"):
        raise HTTPException(403, "请从资金管理页提交")
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > 4_000_000:
            raise HTTPException(413, "文件过大，请分账户导入")
        buf.extend(chunk)
    try:
        data = json.loads(buf)
    except (ValueError, RecursionError):
        raise HTTPException(400, "请检查 JSON 文件格式") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "需要一份账户记录")
    return data


@router.get("", response_class=HTMLResponse)
def page(request: Request, user=Depends(get_current_user)):
    return templates.TemplateResponse(request, "funds.html", {"demo": False}, headers=PRIVATE)


@router.get("/state")
def state(user=Depends(_viewer)):
    return _json(funds.dashboard(user["id"]))


@router.get("/simulation", response_class=HTMLResponse)
def simulation(user=Depends(get_current_user)):
    nonce = token_urlsafe(24)
    headers = {**PRIVATE, "Content-Security-Policy": simulation_policy(nonce) + "; frame-ancestors 'none'"}
    return HTMLResponse(render_simulation(nonce=nonce), headers=headers)


@router.get("/{account}/versions")
def history(account: str, after: int = 0, limit: int = 100, user=Depends(_viewer)):
    return _result(funds.versions, user["id"], account, after, limit)


@router.post("/{account}/snapshot")
def snapshot(account: str, user=Depends(get_current_user), body=Depends(_payload)):
    raw, rev = body.get("snapshot"), body.get("revision")
    if not isinstance(raw, dict) or raw.get("account") != account or type(rev) is not int:
        raise HTTPException(422, "请核对账户及版本")
    return _result(funds.save_source_snapshot, user["id"], {**raw, "source": "手动核对"}, rev)


@router.post("/{account}/plans/preview")
def preview(account: str, user=Depends(_viewer), body=Depends(_payload)):
    return _result(funds.change, user["id"], account, body)


@router.post("/{account}/plans/{action}")
def plan(account: str, action: str, user=Depends(get_current_user), body=Depends(_payload)):
    return _result(funds.change, user["id"], account, body, action)


@router.get("/example.json")
def example(user=Depends(get_current_user)):
    path = Path(__file__).resolve().parents[2] / "tests/fixtures/account_replay_example.json"
    return _json(json.loads(path.read_text(encoding="utf-8")))


@router.post("/history/replay")
def replay(user=Depends(get_current_user), body=Depends(_payload)):
    from backtest.account_replay import replay_account
    return _result(replay_account, body)


def _example(account):
    if account == "longbridge":
        stocks = [("AAPL.US", "苹果公司", 200), ("MSFT.US", "微软公司", 75),
                  ("NVDA.US", "英伟达", 60), ("TSLA.US", "特斯拉", 45)]
        currency = "USD"
    elif account == "ashare":
        stocks = [("SH600036", "招商银行", 1000), ("SZ000333", "美的集团", 300),
                  ("SH600900", "长江电力", 800), ("SZ000001", "平安银行", 1000)]
        currency = "CNY"
    else:
        raise HTTPException(404, "未知账户")
    pos = [dict(symbol=s, name=n, quantity=q, market_value=m)
           for (s, n, q), m in zip(stocks, [36000, 22500, 18000, 13500])]
    snap = funds.normalize_snapshot(dict(account=account, currency=currency, net_assets=100000,
        available_cash=10000, frozen_cash=0, financing=0, market_value=90000, positions=pos,
        orders=[], as_of=datetime.now(timezone.utc).isoformat(), source="演示数据"))
    donor = stocks[1][0]
    return dict(revision=0, snapshot=snap, failed=False, plans={donor: dict(symbol=donor,
        target="4000", reserved="4000", order_ids=[], fees="0", review=False, currency=currency,
        relation="cumulative", batches=[], amount="4000")})


@router.get("/demo", response_class=HTMLResponse)
def demo(request: Request):
    return templates.TemplateResponse(request, "funds.html", {"demo": True}, headers=PRIVATE)


@router.get("/demo/state")
def demo_state():
    return _json({a: funds.describe(_example(a)) for a in funds.ACCOUNTS})


@router.post("/demo/{account}/preview")
def demo_preview(account: str, body=Depends(_payload)):
    return _result(lambda: funds._trial(_example(account), body)[0])

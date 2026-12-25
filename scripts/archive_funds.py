"""从 Insight 只读接口向指定 4_Trader 按版本归档资金与已确认计划。"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

if __package__:
    from .funds_mcp import FundsClient, FundsError, add_connection_args
else:
    from funds_mcp import FundsClient, FundsError, add_connection_args


def _render(account, state):
    title = {"ashare": "A 股", "longbridge": "长桥港美股"}[account]
    snap = state["snapshot"]
    lines = [f"# {title} · 资金与计划 · 第 {state['revision']} 版", ""]
    if snap is None:
        message = "资金读取失败，尚无已核对的快照。" if state["status"] == "failed" else "尚无已核对的快照。"
        return "\n".join([*lines, message, ""]).encode("utf-8")
    if state["status"] == "failed":
        lines.extend(["> 资金读取失败。下列数值仅为上次核对结果。", ""])
    # ready 和 stale 随时间改变，不写入相同版本的固定内容。
    lines.extend([
        f"快照时间 {snap['as_of']}。金额按 {snap['currency']} 核算。当前状态请在 Web 复核。",
        "",
        "| 净资产 | 持仓市值 | 可用现金 | 冻结 | 融资 | 未冻结预留 | 自由资金 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {snap['net_assets']} | {snap['market_value']} | {snap['available_cash']} | "
        f"{snap['frozen_cash']} | {snap['financing']} | {state['reserved']} | {state['free']} |",
        "",
        "## 实际持仓",
        "",
    ])
    if snap["positions"]:
        lines.extend(["| 代码 | 持有股数 | 市值 |", "| --- | ---: | ---: |"])
        for pos in sorted(snap["positions"], key=lambda x: x["symbol"]):
            lines.append(f"| {pos['symbol']} | {pos['quantity']} | {pos['market_value']} |")
    else:
        lines.append("快照无持仓。")
    lines.extend(["", "## 已确认计划", ""])
    if not state["plans"]:
        lines.append("暂无已确认计划。")
    for plan in sorted(state["plans"], key=lambda x: x["symbol"]):
        status = "待复核" if plan["review"] else "已记录"
        relation = "互斥" if plan["relation"] == "exclusive" else "累计"
        lines.extend([
            f"### {plan['symbol']} · {status}",
            "",
            f"目标 {plan['target']}，已预留 {plan['reserved']}，其中尚未冻结 {plan['unfilled']}，"
            f"缺口 {plan['gap']}。买点关系为{relation}。",
            "",
        ])
        for batch in plan["batches"]:
            lines.append(f"- {batch['price']} {plan['currency']} × {batch['qty']} 股")
        if plan["batches"]:
            lines.append("")
        if plan.get("risk"):
            risk = plan["risk"]
            mode = "盈利加仓" if risk["mode"] == "profit" else "原计划"
            lines.extend([f"{mode}，止损价 {risk['stop']}，风险预算 {risk['budget']} {plan['currency']}。", ""])
            if "protection" in risk:
                lines.extend([f"本轮最高预计利润 {risk['peak_profit']} {plan['currency']}，"
                              f"保护比例 {risk['protection']}。", ""])
    return ("\n".join(lines).rstrip() + "\n").encode("utf-8")


def _directory(root, account):
    path = root
    for component in ("Accounts", account):
        path = path / component
        if path.is_symlink() or path.is_junction():
            raise FundsError("归档路径不能使用符号链接或目录联接")
        path.mkdir(exist_ok=True)
        if path.resolve(strict=True) != path or not path.is_dir():
            raise FundsError("归档位置超出指定目录")
    return path


def _create(path, content):
    """排他创建，不以替换文件的方式提交，不覆盖本地修改。"""
    try:
        with path.open("xb") as output:
            output.write(content)
        return "created"
    except FileExistsError:
        if path.is_symlink() or not path.is_file():
            raise FundsError("归档文件位置异常，请先人工核对")
        if path.stat().st_size == len(content) and path.read_bytes() == content:
            return "unchanged"
        return "conflict"


def _store(root, account, state):
    try:
        content = _render(account, state)
    except (KeyError, ValueError, TypeError, AttributeError):
        raise FundsError("快照不完整，无法生成本版归档") from None
    version = state["revision"]
    path = _directory(root, account) / f"r{version}.md"
    status = _create(path, content)
    if status == "conflict":
        suffix = hashlib.sha256(content).hexdigest()[:16]
        path = path.with_name(f"r{version}.server-{suffix}.md")
        if _create(path, content) == "conflict":
            raise FundsError("本地原件和服务器副本均有变更，已保留两份文件，请手动核对")
    return status, path.relative_to(root).as_posix()


def _sync_account(client, root, account, latest):
    # 本轮以启动时读到的版本为终点。每次从第 1 版核对，补齐离线期间或本地缺失的文件。
    end = latest["revision"]
    summary = {"source": latest["status"], "coverage": "all", "revision": end,
               "created": 0, "unchanged": 0, "conflicts": []}
    if not end:
        return dict(summary, status="no_snapshot")
    cursor = 0
    while cursor < end:
        page = client.get_versions(account, after=cursor)
        if page is None:
            summary["coverage"] = "latest_only"
            page = {"versions": [latest], "more": False}
        for row in page["versions"]:
            status, path = _store(root, account, row)
            if status == "conflict":
                summary["conflicts"].append(path)
            else:
                summary[status] += 1
            cursor = row["revision"]
            if cursor == end:
                summary["file"] = path
                break
        if cursor < end and not page["more"]:
            raise FundsError("版本列表提前结束，已保留可核对的归档，请重试")
    if summary["conflicts"]:
        summary["status"] = "conflict"
    else:
        summary["status"] = "created" if summary["created"] else "unchanged"
    return summary


def archive(client, trader_dir):
    root = Path(trader_dir).expanduser()
    if root.name != "4_Trader" or root.is_symlink() or root.is_junction() or not root.is_dir():
        raise FundsError("请显式指定现有的 4_Trader 目录")
    root = root.resolve(strict=True)
    return {account: _sync_account(client, root, account, state)
            for account, state in client.get_state().items()}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    add_connection_args(parser)
    parser.add_argument("--trader-dir", required=True, type=Path, help="现有 4_Trader 完整路径")
    args = parser.parse_args()
    try:
        result = archive(FundsClient(args.base_url, args.token_file), args.trader_dir)
    except (FundsError, OSError) as exc:
        parser.error(str(exc) if isinstance(exc, FundsError) else "归档文件操作失败，请检查目录和权限")
    print(json.dumps(result, ensure_ascii=False))
    return int(any(r["status"] == "conflict" or r["source"] == "failed" for r in result.values()))


if __name__ == "__main__":
    raise SystemExit(main())

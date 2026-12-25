"""只读导入账户。默认向 stdout 输出快照，指定已有 Web 用户时才更新其账本。"""

import argparse
import csv
from decimal import Decimal
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data.insight_accounts import LongbridgeReader, SourceError, ashare_snapshot


def _external(path):
    path = Path(path).expanduser().resolve()
    if path.is_relative_to(ROOT):
        raise SourceError("请将授权文件、个人数据与 Web 数据库放在仓库之外")
    return path


def _object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise SourceError("输入 JSON 存在重复字段")
    return dict(pairs)


def _load(path):
    with _external(path).open(encoding="utf-8-sig") as src:
        value = json.load(src, object_pairs_hook=_object, parse_float=Decimal)
    if not isinstance(value, dict):
        raise SourceError("请提供 JSON 对象")
    return value


def _csv(path, fields):
    with _external(path).open(encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src)
        keys = reader.fieldnames or []
        if len(keys) != len(set(keys)) or not set(fields).issubset(keys):
            raise SourceError("Notion CSV 缺列或列名重复")
        return list(reader)


def capture(args):
    evidence = _load(args.evidence)
    if args.account == "longbridge":
        return LongbridgeReader(_load(args.grant), args.account_ref).fetch(evidence)
    holdings = _csv(args.positions, ("代码", "数量", "币种"))
    orders = _csv(args.orders, ("记录键", "证券代码", "方向", "状态", "委托数量", "成交数量"))
    return ashare_snapshot(evidence, args.account_ref, holdings, orders)


def _web_user(email):
    from config import Config
    from web import db

    if not Path(Config.WEB_DB_PATH).is_file():
        raise SourceError("请先初始化 Web 数据库并注册用户")
    user = db.get_user_by_email(email)
    if not user:
        raise SourceError("指定的 Web 用户不存在")
    return user["id"]


def sync(args):
    if not args.user_email:
        return capture(args)
    from web import funds

    uid = _web_user(args.user_email)
    try:
        snapshot = capture(args)
        funds.save_source_snapshot(uid, snapshot)
    except funds.Conflict:
        # 较早的截图不能让已核对的新快照失效。
        raise SourceError("快照时间冲突，已保留原版本") from None
    except Exception:
        # 只有已指定为持续更新来源的任务可以冻结确认。手动试导入不能污染原快照。
        if args.scheduled or args.watch is not None:
            funds.mark_source_failure(uid, args.account)
        raise
    return {"ok": True, "account": args.account, "as_of": snapshot["as_of"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account", choices=["ashare", "longbridge"])
    parser.add_argument("--account-ref", required=True, help="只读授权和核对文件中的账户别名")
    parser.add_argument("--evidence", required=True, help="A 股截图转录或长桥融资与冻结确认 JSON")
    parser.add_argument("--grant", help="独立服务提供的长桥只读 OAuth 凭据文件")
    parser.add_argument("--positions", help="Notion A 股持仓 CSV")
    parser.add_argument("--orders", help="Notion 同批次委托 CSV")
    parser.add_argument("--user-email", help="保存到此 Web 用户的账本，省略则只向标准输出打印快照")
    schedule = parser.add_mutually_exclusive_group()
    schedule.add_argument("--scheduled", action="store_true",
                          help="由外部调度器运行一次，采集失败时标记该用户的对应账户")
    schedule.add_argument("--watch", type=int, help="长桥定期复查的间隔秒数，至少 30 秒")
    args = parser.parse_args(argv)
    if args.account == "longbridge":
        if not args.grant or args.positions or args.orders:
            parser.error("长桥需要 --grant 及 --evidence，不读取 CSV")
    elif not args.positions or not args.orders or args.grant:
        parser.error("A 股需要 --positions 及 --orders，不接受 OAuth 凭据")
    if args.scheduled and not args.user_email:
        parser.error("--scheduled 必须指定已有 Web 用户")
    if args.watch is not None and (args.watch < 30 or not args.user_email or args.account != "longbridge"):
        parser.error("--watch 仅供长桥定期同步到已有 Web 用户，间隔至少 30 秒")
    while True:
        try:
            result, status = sync(args), 0
        except SourceError as exc:
            result, status = {"ok": False, "error": str(exc)}, 1
        except Exception:
            # 不将券商原始响应、用户信息、凭据或文件路径泄漏到定时任务日志。
            result, status = {"ok": False, "error": "未完成同步，请检查文件、账户和数据库"}, 1
        print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
        if args.watch is None:
            return status
        time.sleep(args.watch)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())

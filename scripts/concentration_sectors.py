"""将仓库外的行业研究标签归并为集中度分组，不读取账户或历史收益。

行业是单一主风险归属的研究假设，非指数成分穿透。杠杆取产品每日目标
绝对值或目标上限，供粗算总敞口，不能用来重建多日收益或券商保证金。
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re


# 沿用本地 sector_map 的业务说明。即使没有行情代理，也可按业务分类。
# 存储芯片归半导体，服务器与磁盘归算力硬件，红外成像不归通信光纤。
GROUPS = {
    "半导体": (
        "集成电路设计与半导体", "芯片设计与制造", "晶圆制造与封装测试",
        "半导体材料与设备", "半导体存储器",
    ),
    "光通信": ("光纤光缆与光通信", "光通信器件与光缆", "特种玻璃与光纤"),
    "算力与电子硬件": (
        "云计算与算力服务", "服务器及数据存储", "电子元器件", "智能设备及互联网服务",
        "红外光学与成像", "加密挖矿转型算力服务",
    ),
    "软件与网络安全": ("技术咨询与信息服务", "企业与通信软件", "网络安全"),
    "医药与医疗": (
        "生物技术与新药研发", "基因技术与精准医疗", "居家医疗服务",
        "远程医疗与数字健康", "制药", "医疗器械",
    ),
    "金属与矿业": (
        "有色金属采矿与冶炼", "有色及工业金属采矿与冶炼", "金矿开采与勘探",
        "稀土与战略矿产", "铜矿与多金属开采",
    ),
    "金融": ("保险与多元化控股", "商业银行", "证券经纪与交易平台", "金融科技与线上信贷"),
    "数字资产": ("数字资产交易与支付", "数字资产储备企业"),
    "互联网与电商": (
        "中国互联网与电子商务", "电子商务与即时配送", "互联网搜索与数字广告",
        "在线房屋交易", "在线旅游平台",
    ),
    "消费与文旅": ("演出、电影与票务", "运动服饰", "邮轮旅游"),
    "能源与电力": (
        "油气勘探与生产", "炼油与燃料", "燃料电池发电", "海上风电安装与运维",
        "核能与小型反应堆",
    ),
    "汽车与自动化": ("新能源汽车", "电动车、自动驾驶与传感器", "仓储机器人与自动化", "锂电池技术"),
    "航天与卫星": ("航天、卫星与发射服务",),
}
EQUITIES = {label: group for group, labels in GROUPS.items() for label in labels}

# 2026 年样本的发行人产品资料。韩国普通股和境外对应凭证统一为发行人风险。
# 元组为标的、带方向的每日目标倍数、主行业、来源。指数以 INDEX: 为前缀。
_SEMIS = "https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs"
_HKEX = "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/"
FUNDS = {
    "03121.HK": ("INDEX:KOSPI200", 1, "宽基指数", _HKEX + "0612/2026061200719_c.pdf"),
    "07709.HK": ("000660.KR", 2, "半导体", _HKEX + "0528/2026052801228.pdf"),
    "07747.HK": ("005930.KR", 2, "半导体", _HKEX + "0831/2026083100760.pdf"),
    "AAOZ.US": ("AAOI.US", -2, "光通信", "https://www.tradretfs.com/aaoz"),
    "AVS.US": ("AVGO.US", -1, "半导体",
               "https://www.direxion.com/product/daily-avgo-bull-and-bear-leveraged-single-stock-etfs"),
    "DAMD.US": ("AMD.US", -2, "半导体", "https://www.defianceetfs.com/DAMD/"),
    "MSTZ.US": ("MSTR.US", -2, "数字资产", "https://www.rexshares.com/MSTZ/"),
    "NVD.US": ("NVDA.US", -2, "半导体", "https://graniteshares.com/etfs/nvd/"),
    "NVDL.US": ("NVDA.US", 2, "半导体", "https://graniteshares.com/etfs/nvdl/"),
    "SKDD.US": ("000660.KR", -2, "半导体", "https://graniteshares.com/etfs/skdd/"),
    "SOXL.US": ("INDEX:ICESEMIT", 3, "半导体", _SEMIS),
    "SOXS.US": ("INDEX:ICESEMIT", -3, "半导体", _SEMIS),
    "SQQQ.US": ("INDEX:NDX", -3, "宽基指数", "https://www.proshares.com/our-etfs/leveraged-and-inverse/sqqq"),
    "TQQQ.US": ("INDEX:NDX", 3, "宽基指数", "https://www.proshares.com/our-etfs/leveraged-and-inverse/tqqq"),
    "TSLL.US": ("TSLA.US", 2, "汽车与自动化",
                "https://www.direxion.com/product/daily-tsla-bull-and-bear-leveraged-single-stock-etfs"),
    "TSMX.US": ("TSM.US", 2, "半导体",
                "https://www.direxion.com/product/daily-tsm-bull-and-bear-leveraged-single-stock-etfs"),
}


def canonical(code):
    if isinstance(code, str) and re.fullmatch(r"[0-9]{1,5}\.HK", code):
        return code[:-3].zfill(5) + ".HK"
    if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9./-]{0,15}\.US", code):
        return code
    raise ValueError("非标准证券代码")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复键")
        result[key] = value
    return result


def classify(mapping, bars):
    """仅处理已经核对过的业务标签和产品。遇到未知产品即停止，避免静默降为 1 倍。"""
    raw = _unique((canonical(k), v) for k, v in mapping.items())
    universe = _unique((canonical(k), None) for k in bars)
    if not raw or raw.keys() != universe.keys():
        raise ValueError("行业表与日线样本不一致")
    result = {}
    base_groups = {}
    for code, entry in sorted(raw.items()):
        label = entry.get("industry") if isinstance(entry, dict) else None
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"{code} 缺少业务说明")
        business = label.split("（", 1)[0].strip()
        if code in FUNDS:
            base, factor, group, source = FUNDS[code]
            kind = "index_etf" if base.startswith("INDEX:") else "single_stock_etf"
            basis = "daily_target"
            if code in {"07709.HK", "07747.HK"}:
                basis = "daily_target_ceiling"
            elif code == "03121.HK":
                basis = "index_tracking"
        elif business in EQUITIES:
            base, factor, group, source = code, 1, EQUITIES[business], "sector_map.industry"
            kind, basis = "equity", "market_value"
        else:
            raise ValueError(f"{code} 未核实行业或产品倍数")
        if base_groups.setdefault(base, group) != group:
            raise ValueError(f"{base} 与关联产品的行业不一致")
        result[code] = dict(industry=group, underlying=base, direction=1 if factor > 0 else -1,
                            leverage=abs(factor), kind=kind, basis=basis, source=source,
                            business=business, look_through=False)
    return result


def gross_exposure(market_values, sectors):
    """输入同币种市值，分行业及标的按绝对目标敞口加总，正反不抵扣。"""
    groups, bases = Counter(), Counter()
    for code, value in _unique((canonical(k), v) for k, v in market_values.items()).items():
        info = sectors[code]
        gross = abs(value) * info["leverage"]
        if not math.isfinite(gross) or info["leverage"] <= 0:
            raise ValueError("无效市值或倍数")
        groups[info["industry"]] += gross
        bases[info["underlying"]] += gross
    return dict(industry=dict(groups), underlying=dict(bases))


def write_snapshot(folder):
    root = folder.resolve(strict=True)
    if not root.is_dir() or root.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("仅允许使用仓库外已有的私人目录")

    def read(name):
        path = root / name
        if path.resolve() != path:
            raise ValueError("拒绝重定向的输入路径")
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)

    result = classify(read("sector_map.json"), read("bars.json"))
    with (root / "concentration_sectors.json").open("x", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return dict(symbols=len(result), industries=Counter(r["industry"] for r in result.values()),
                risk_sources=len({r["underlying"] for r in result.values()}),
                kinds=Counter(r["kind"] for r in result.values()),
                leveraged=sum(r["leverage"] > 1 for r in result.values()),
                inverse=sum(r["direction"] < 0 for r in result.values()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    print(json.dumps(write_snapshot(parser.parse_args().directory)))

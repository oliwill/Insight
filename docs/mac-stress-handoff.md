# Insight 组合风险研究交接

分支 `codex/insight-risk-handoff-20261225`。在 macOS 的仓库根目录操作。研究工具只读本地历史输入，不依赖券商登录。Web 使用独立本地数据库，演示页和真实账本隔离。这里不包含生产部署、下单或风控自动执行。

## 从 Mac 开始

首次使用可在空目录运行以下命令。已有代码时可用 `git fetch origin` 和 `git worktree add --detach ../insight-risk origin/codex/insight-risk-handoff-20261225` 单独检出，进入新目录后新建本地工作分支。保留原目录未提交修改。

```bash
git clone --branch codex/insight-risk-handoff-20261225 https://github.com/oliwill/Insight.git insight-risk
cd insight-risk
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/test_portfolio_stress.py tests/test_stress_cases.py tests/test_stress_view.py -q
python -m uvicorn web.app:app --host 127.0.0.1 --port 18748
```

浏览器访问 [本机演示页](http://127.0.0.1:18748/funds/demo) 或 [健康检查](http://127.0.0.1:18748/health)。`/funds` 使用登录。历史回放 HTML 可直接离线打开。截图 OCR 依赖 Windows 组件，Mac 上使用现有结构化快照。不要复制 Windows 的 .env、令牌、浏览器会话或 SQLite 到仓库。

## 复算离线样本

私人工作区有独立输入包，源码和测试不含真实账户数据。把输入包解压到仓库外，目录根部应有 `prior.json` 和同一批历史 JSON。以下路径是示例，先将 PRIVATE 指向解压后的实际位置。在另一终端执行。

```bash
source .venv/bin/activate
PRIVATE="$HOME/Documents/InsightReplay"
OUT="$(mktemp -d "$HOME/Documents/InsightResults.XXXXXX")"
python scripts/replay_stress.py --source "$PRIVATE" --prior "$PRIVATE/prior.json" --out "$OUT" --name pressure
open "$OUT/pressure.html"
```

不传 `--out` 只打印摘要。有同名文件时拒绝覆盖。输入包含交易日账、拆合股、汇率、行情、财务快照、行业代理、A 股独立截面和前轮校验曲线。未带原始凭证与早期叙事脚本。没有私人输入时可运行合成测试与演示，勿用演示账本代替年度数据。

## 本轮代码与下一个判断

- [研究定义](portfolio-stress.md)、`backtest/portfolio_stress.py` 定义市场分档、业务共振、相关邻居和压力计算。运行 `scripts/replay_stress.py` 先校验前轮日收益与回撤，再导出 73 组结果。图表入口为 `web/stress_view.py`。原核心仓和交易仓按既有保护线退出。
- 上轮双线与三档主试验为配对对照。高收益候选沿用个股退出、调整现金并限制新增敞口，其风险约束较宽。下一轮先核对跨年成本，按固定防守、动态切换、只处理年初杠杆三个时间对照做样本外检验，拆分融资与新单过滤效果。重点检查收益是否集中于单个持仓、组合压力是否改善、换手费用是否抵消优势。
- Web 已包含资金看板、计划试算、账户桥接与对话校准。压力报告仍为本地独立交互页。待验证后可把相关组成员、预留冲突与减仓释放量接入计划预览。不要自动下单或自动应用研究参数。
- 交接分支在 Windows 的干净目录完成测试与复算。macOS 真机、券商服务与外部部署均未在这一轮验证。

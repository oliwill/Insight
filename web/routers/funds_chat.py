"""账户只读问答。模型只能解释固定的通用概念，不接收用户问题或账目。"""
from copy import deepcopy
from decimal import Decimal
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends

from config import Config
from web import funds, llm_client
from web.deps import get_current_user
from web.routers.funds import _payload, _result

router = APIRouter(prefix="/funds")

TOPICS = {
    "gap": ("资金缺口", "缺口|不够|够不够|够吗|还差|试算|这笔|差多少|能否确认"),
    "events": ("账户变更", "变更|变动|变化|最近|上次"),
    "reserve": ("资金预留", "预留|计划占用|调出|调入"),
    "positions": ("持仓占用", "持仓|占用|哪只|集中"),
    "limits": ("融资和总仓位上限", "超限|融资|上限|杠杆"),
    "cash": ("可用现金与冻结", "现金|余额|余钱|可用|冻结|还有多少|剩多少"),
}
SYSTEM = "仅用一句中文解释指定的通用金融术语。不要数字、建议、链接、示例或个人化判断。"


def _offer(topic):
    if not llm_client.llm_available() or topic not in TOPICS:
        return None
    try:
        url = urlsplit(Config.LLM_BASE_URL)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment or not re.fullmatch(r"[A-Za-z0-9.:-]+", url.netloc)):
            return None
        return {"host": url.netloc, "term": TOPICS[topic][0], "instruction": SYSTEM}
    except ValueError:
        return None


def _concept(offer):
    try:
        text = llm_client.complete(offer["instruction"], offer["term"], max_tokens=130, temperature=0)
    except Exception:
        return None
    # 只接受简短通用中文，绝不把模型结果解析为金额、用户操作或下一轮上下文。
    if (not isinstance(text, str) or not re.fullmatch(r"[\u4e00-\u9fff，。！？、（）]{2,120}", text)
            or re.search("零|一|二|三|四|五|六|七|八|九|十|百|千|万|亿|建议|应该|买入|卖出|加仓|减仓|你|您", text)):
        return None
    return text


def _explain(user_id, account, body):
    if account not in funds.ACCOUNTS:
        raise ValueError("账户无效")
    question = body.get("question")
    if not isinstance(question, str) or not 0 < len(question.strip()) <= 240:
        raise ValueError("请输入不超过 240 字的问题")
    state = funds.dashboard(user_id)[account]
    revision = body.get("revision")
    if type(revision) is not int or revision != state["revision"]:
        raise funds.Conflict("账户已变动，请重新核对并试算")
    snap = state.get("snapshot")
    if not snap:
        return {"answer": "请先在当前账户核对一份资金快照。"}
    topic = next((k for k, (_, words) in TOPICS.items() if re.search(words, question)), None)
    if not topic and re.search("为什么|怎么[算来]|展开|具体|再解释", question):
        prior = body.get("previous")
        if isinstance(prior, str) and prior in TOPICS:
            topic = prior
    trial = body.get("trial")
    variant = None
    # 对话内的假设不改原试算和预留。只接受明确的批次编号和股数。
    change = re.fullmatch(r"\s*把?第([一二三四五六七八九]|[1-9]\d?)笔改[成为]?(\d{1,10})股[呢吗？? ]*", re.sub(r"\s+", "", question))
    if change:
        if not isinstance(trial, dict) or not isinstance(trial.get("batches"), list):
            raise ValueError("请先在计划试算中逐笔填写价格与股数")
        num = change[1]
        index = int(num) - 1 if num.isdigit() else "一二三四五六七八九".index(num)
        if index >= len(trial["batches"]) or not isinstance(trial["batches"][index], dict):
            raise ValueError("当前试算没有这一批次")
        variant = trial = deepcopy(trial)
        variant["batches"][index]["qty"] = int(change[2])
        topic = "gap"
    if not topic:
        return {"answer": "我可以核对现金、持仓、预留、资金缺口、超限和变动。这里只做试算，不执行操作或推荐仓位。"}

    def money(value):
        return f"{Decimal(value):,.2f} {snap['currency']}"

    if topic == "gap":
        if not isinstance(trial, dict):
            return {"answer": "请先在计划试算中填入金额或各批股数，完成试算后再问我资金缺口。"}
        if trial.get("revision", revision) != revision:
            raise funds.Conflict("试算已过期，请重新核对")
        result = funds.change(user_id, account, {**trial, "revision": revision}, action="preview")
        plan = result["plan"]
        answer = (f"{plan['symbol']} 完整计划需要 {money(plan['target'])}，其中关联冻结覆盖 {money(result['overlap'])}。"
                  f"本次可安排 {money(result['available'])}，原缺口 {money(result['before_gap'])}。"
                  f"按你填写的条件试算后还差 {money(result['gap'])}。")
        if result["transfer"]:
            answer += f"其中拟调入其他预留 {money(result['transfer'])}。"
        if result["blocked"]:
            answer += " ".join(result["blocked"]) + "。"
        if variant:
            answer += "仅在对话里试算，页面原计划未改动。"
    elif topic == "positions":
        largest = sorted(snap["positions"], key=lambda p: Decimal(p["market_value"]), reverse=True)[:3]
        answer = f"持股总市值 {money(snap['market_value'])}。" + " ".join(
            f"{p['symbol']} 占用 {money(p['market_value'])}。" for p in largest)
    elif topic == "events":
        answer = "最近的账户记录如下。\n" + "\n".join(
            f"{e['created_at']}  {e['event']}" for e in state["events"][:3])
    elif topic == "reserve":
        answer = f"扣除与冻结重叠的部分后，另有 {money(state['reserved'])} 预留。" + " ".join(
            f"{p['symbol']} 占用 {money(p['unfilled'])}，缺口 {money(p['gap'])}。"
            for p in sorted(state["plans"], key=lambda p: p["unfilled"], reverse=True)[:5])
    elif topic == "limits":
        limits = state["limits"]
        answer = (f"股票市值上限 {money(limits['stock_limit'])}，融资上限 {money(limits['debt_limit'])}。"
                  f"按减持所得优先偿还融资计算，最低调整额为 {money(limits['excess'])}。")
    else:
        answer = (f"券商可用现金 {money(snap['available_cash'])}，已扣冻结 {money(snap['frozen_cash'])}。"
                  f"另扣预留 {money(state['reserved'])} 后，账面余量为 {money(state['free'])}。跨币种需分开核对。")
    if state["status"] != "ready":
        answer = "账户已过期或同步失败，以下仅供历史核对。\n" + answer
    offer = _offer(topic)
    response = {"answer": answer, "topic": topic, "offer": offer, "variant": variant}
    if body.get("authorize") is True:
        if not offer or body.get("consent") != offer:
            raise ValueError("服务或发送内容已变更，请重新确认")
        response["concept"] = _concept(offer) or "这次未获得可用的概念说明，核算结果不受影响。"
    return response


@router.post("/{account}/chat")
def chat(account: str, body=Depends(_payload), user=Depends(get_current_user)):
    return _result(_explain, user["id"], account, body)

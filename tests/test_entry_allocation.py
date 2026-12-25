"""首仓与资金轮动的合成回放，不读取账户、文件或外部行情。"""
from types import SimpleNamespace

import pytest

from backtest.annual_simulation import START, Settings
from backtest.entry_allocation import Allocation, AllocationBook, Grade, grade, parts, size_plan


FIRST, NEXT, LAST = "2026-01-02", "2026-01-05", "2026-01-06"
NEW, OLD, WEAK = "NEW.US", "OLD.US", "WEAK.US"


def order(k=NEW, qty=100, side="BUY", price=100.):
    return dict(symbol=k, qty=qty, side=side, price=price, fee=1., currency="USD")


def synthetic(*, held=0, ledger=None, downgrade=False, **options):
    """恒价账户期初净值 10,000 美元。每多持 1 股，融资后余量减少 100 美元。"""
    dates = [START, FIRST, NEXT, LAST]
    symbols = (NEW, OLD, WEAK)
    holdings = {OLD: {"qty": held}} if held else {}
    market = SimpleNamespace(
        initial=dict(fx=8., holdings=holdings, cash={"USD": 10000.-held*100, "HKD": 0.}),
        dates=dates, lots={k: 1 for k in symbols}, days={k: dates for k in symbols},
        split={k: {} for k in symbols}, fx={}, flows={}, carried=[], ledger=ledger or {},
        bars={k: {d: dict(open=100., close=100.) for d in dates} for k in symbols},
        signal=lambda *args: (3, 90., 2.),
    )

    def quality(k, day):
        prior = dates[dates.index(day)-1]
        if k == NEW and not (downgrade and day >= NEXT):
            return Grade(5, True, prior)
        return Grade(1, False, prior)

    spec = Allocation(profit="off", **options)
    return AllocationBook(market, quality, spec, config=Settings(apr=0.))


@pytest.mark.parametrize("count,fraction,expected", [
    (1, .5, (1, 0)), (2, .9, (1, 1)), (5, .5, (3, 2)),
    (6, 2/3, (4, 2)), (6, 1., (6, 0)),
])
def test_first_and_extra_are_whole_lots(count, fraction, expected):
    assert parts(count, fraction) == expected


def test_plan_charges_both_buys_and_exit_and_requires_full_funding():
    def plan(**kwargs):
        return size_plan(FIRST, 100000, 100, 99, 1, 10, True, Allocation(),
                         lambda price, qty: 5., **kwargs)

    full = plan()
    assert (full.first, full.extra) == (90, 50)
    assert full.loss == 90 + 1.5*50 + 3*5 <= full.budget
    assert full.debit == 9005 and full.reserve == 100.5*50 + 5
    assert plan(capacity=full.debit+full.reserve) == full
    assert plan(capacity=full.debit+full.reserve-.01) is None
    assert plan(limit=.005) is None


def test_grade_uses_only_previous_completed_trading_day():
    signal = SimpleNamespace(price=100, short=95, long=90, state="突破")
    observed = []

    def at(k, d):
        observed.append((k, d))
        return dict(industry=False, fund=True, operating=1)

    ev = SimpleNamespace(m=SimpleNamespace(days={NEW: [FIRST, NEXT]}),
                         signals={NEW: {FIRST: signal, NEXT: None}}, at=at)
    assert grade(ev, NEW, FIRST) == Grade()
    assert grade(ev, NEW, NEXT) == Grade(4, True, FIRST)
    assert grade(ev, NEW, LAST) == Grade()
    assert observed == [(NEW, FIRST)]


def test_graded_entry_reserves_ceiling_and_fees_and_blocks_same_day_add():
    book = synthetic(ledger={FIRST: [order(), order()]})
    book.session(FIRST, START)
    plan = book.plans[NEW]
    assert (book.pos[NEW], plan.extra, book.targets[NEW]) == (6, 3, 9)
    assert plan.budget == 100 and plan.loss <= plan.budget
    assert book.reserve[NEW] >= plan.reserve > plan.extra * plan.ceiling
    assert book.available(NEW) == book.room()
    assert book.available(WEAK) == pytest.approx(book.room()-book.reserve[NEW])
    assert not book.additions and len(book.entries) == 1


def test_above_ceiling_waits_then_planned_fill_releases_reserve_exactly_once():
    book = synthetic(ledger={FIRST: [order()], NEXT: [order(price=101.01)],
                             LAST: [order(price=101.), order(price=101.)]}).run()
    assert book.pos[NEW] == 9 and book.events["planned"] == 1
    assert not book.plans and not book.reserve and not book.targets
    addition, = book.additions
    assert addition["day"] == LAST and addition["risk"] <= addition["budget"]
    assert not addition["auto"]
    assert book.daily_reserved[0] == book.daily_reserved[1] > book.daily_reserved[2] == 0


@pytest.mark.parametrize("funding,accepted", [("hold", False), ("release", True), ("rotate", True)])
def test_first_release_lower_priority_reserve_without_selling(funding, accepted):
    book = synthetic(held=118, funding=funding, ledger={FIRST: [order(WEAK), order()]})
    book.session(FIRST, START)
    assert book.pos[OLD] == 118 and book.pos[WEAK] == 2
    assert bool(book.pos[NEW]) == accepted
    if accepted:
        move, = book.moves
        assert set(move["freed"]) == {WEAK} and move["sales"] == []
        assert move["before"] < move["need"] <= move["after"]
        assert set(book.plans) == set(book.targets) == set(book.reserve) == {NEW}
    else:
        assert not book.wait and not book.moves
        assert set(book.reserve) == {WEAK}


def test_failed_funding_preserves_existing_reserve_and_holdings():
    book = synthetic(held=122, funding="release", ledger={FIRST: [order(WEAK), order()]}).run()
    assert not book.moves and not book.releases and not book.wait
    assert book.pos[OLD] == 122 and not book.pos[NEW]
    assert set(book.plans) == {WEAK} and book.reserve[WEAK] > 0


def test_shortfall_queues_then_sells_only_needed_shares_at_next_open():
    book = synthetic(held=122, ledger={FIRST: [order()]})
    book.session(FIRST, START)
    assert book.wait == {NEW: FIRST} and book.events["no_room"] == 1
    assert book.pos[OLD] == 122 and not book.entries and not book.moves
    book.session(NEXT, FIRST)
    assert not book.wait and book.entries[0]["deferred"] and book.entries[0]["asof"] == FIRST
    move, = book.moves
    assert move["day"] == NEXT and move["before"] < move["need"] <= move["after"]
    assert move["sales"][0][:3] == (OLD, 2, 100)
    assert book.pos[OLD] == 120 and book.pos[NEW] == 6
    assert book.room() >= sum(book.reserve.values())
    assert [item[1:3] for item in book.changes] == [(OLD, "rotate"), (NEW, "buy")]


def test_downgrade_before_reopening_cancels_rotation_without_side_effects():
    book = synthetic(held=122, ledger={FIRST: [order()]}, downgrade=True).run()
    assert book.events["downgrade"] == 1 and book.pos[OLD] == 122
    assert not book.wait and not book.pos[NEW] and not book.moves and not book.changes


@pytest.mark.parametrize("sold", [1, 50, 100])
def test_real_sale_cancels_plan_even_when_simulated_sale_rounds_to_zero(sold):
    book = synthetic(ledger={FIRST: [order()], NEXT: [order(qty=sold, side="SELL")],
                             LAST: [order()]}).run()
    assert not book.additions
    assert len(book.releases) == 1 and book.releases[0]["day"] == NEXT
    if sold != 100:
        assert not book.plans and not book.reserve and not book.targets
    else:
        assert book.entries[-1]["day"] == LAST


def test_close_invalidates_plan_and_structure_exit_waits_for_open():
    book = synthetic(stops=True, ledger={FIRST: [order()]})
    book.m.bars[NEW][FIRST]["close"] = 89.
    book.m.bars[NEW][NEXT]["open"] = 83.
    book.session(FIRST, START)
    assert NEW in book.stopping and book.pos[NEW] == 6
    assert not book.reserve and book.releases[0]["why"] == "结构失效"
    book.session(NEXT, FIRST)
    assert book.changes[-1] == (NEXT, NEW, "structure", -6, 83.)
    assert not book.stopping and not book.fences and not book.pos


def test_expiry_counts_sessions_not_weekend_days():
    book = synthetic(expiry=1, ledger={FIRST: [order()]}).run()
    assert book.daily_reserved[0] == book.daily_reserved[1] > 0
    assert book.daily_reserved[-1] == 0
    assert [(r["why"], r["day"]) for r in book.releases] == [("到期", LAST)]


def test_no_information_does_not_make_a_holding_a_low_rank_donor():
    book = synthetic(held=122, ledger={FIRST: [order()]})
    known = book.grades
    book.grades = lambda k, d: Grade() if k == OLD else known(k, d)
    book.run()
    assert book.pos[OLD] == 122 and not book.moves and not book.pos[NEW]


def test_queue_orders_by_new_quality_ahead_of_old_technical_score():
    book = synthetic(held=122, ledger={FIRST: [order(), order(WEAK)]})
    book.m.signal = lambda k, d: (3 if k == NEW else 1, 90., 2.)
    book.grades = lambda k, d: Grade({OLD: 1, NEW: 3, WEAK: 5}[k], k != OLD,
                                     START if d == FIRST else FIRST)
    book.session(FIRST, START)
    assert set(book.wait) == {WEAK, NEW}
    book.session(NEXT, FIRST)
    assert [entry["k"] for entry in book.entries] == [WEAK, NEW]


def test_pending_exit_supplies_funds_before_any_voluntary_sale():
    book = synthetic(held=122, ledger={FIRST: [order()]})
    book.session(FIRST, START)
    book.stopping.add(OLD)
    book.session(NEXT, FIRST)
    assert [r[2] for r in book.changes] == ["structure", "buy"]
    assert not book.moves and book.entries[0]["deferred"]


def test_passive_drop_cancels_an_unaffordable_plan():
    book = synthetic(held=120, ledger={FIRST: [order()]})
    book.session(FIRST, START)
    assert book.reserve[NEW] > 0
    book.m.bars[OLD][NEXT] = dict(open=90., close=90.)
    book.session(NEXT, FIRST)
    assert not book.plans and not book.reserve and not book.targets
    assert book.releases[0]["why"] == "余额收缩"
    assert book.pos[NEW] == 6 and book.room() >= 0


@pytest.mark.parametrize("downgrade", [True, False])
def test_auto_requires_confirmed_premium_on_following_session(downgrade):
    book = synthetic(auto=True, downgrade=downgrade, ledger={FIRST: [order()]})
    book.session(FIRST, START)
    book.session(NEXT, FIRST)
    if downgrade:
        assert book.pos[NEW] == 6 and not book.additions and book.reserve[NEW] > 0
    else:
        assert book.pos[NEW] == 9 and not book.reserve and book.additions[0]["auto"]


def test_split_adjusts_both_sides_of_prior_close_confirmation():
    book = synthetic(auto=True, ledger={FIRST: [order()]})
    book.m.bars[NEW][FIRST]["close"] = 99.
    book.m.split[NEW][NEXT] = 2
    book.m.bars[NEW][NEXT] = dict(open=50., close=50.)
    book.m.bars[NEW][LAST] = dict(open=50., close=50.)
    book.session(FIRST, START)
    reserve = book.reserve[NEW]
    book.session(NEXT, FIRST)
    assert not book.additions and book.pos[NEW] == 12
    assert book.reserve[NEW] == pytest.approx(reserve)
    assert book.plans[NEW].price == 50 and book.fences[NEW] == 45
    book.session(LAST, NEXT)
    assert book.additions[0]["day"] == LAST and book.pos[NEW] == 18


def test_hk_lots_and_budget_in_quote_currency_reserve_in_usd():
    book = synthetic()
    hk = "00123.HK"
    book.lots[hk] = 100
    book.day = FIRST
    book.px[hk] = 10.
    book.grades = lambda k, d: Grade(5, True, START)
    book.m.signal = lambda k, d: (3, 9.5, .2)
    book.buy(hk, None)
    plan = book.plans[hk]
    assert plan.first % 100 == plan.extra % 100 == 0 and plan.extra > 0
    assert plan.loss <= plan.budget == 800
    assert plan.reserve/8 < book.reserve[hk] < plan.reserve
    assert book.room() >= book.reserve[hk] > 0


def test_retry_without_selling_can_pass_on_later_funds_only():
    b = synthetic(held=130, funding="retry")
    b.day = FIRST
    b.fill(order())
    assert b.wait[NEW] == FIRST
    b.day = NEXT
    b.px[NEW] = 100.
    b.buy(NEW, None, {OLD, NEW})
    assert not b.pos[NEW] and b.pos[OLD] == 130
    assert not b.moves


@pytest.mark.parametrize("allow,price,filled", [(False,98,False), (True,98,True), (True,90,False)])
def test_retest_cannot_add_at_or_below_invalidation(allow,price,filled):
    b = synthetic(allow_retest=allow)
    b.day = FIRST
    b.fill(order())
    b.day = NEXT
    b.fill(order(price=price))
    assert bool(b.additions) is filled
    if filled:
        assert b.additions[0]["risk"] <= b.additions[0]["budget"]


def test_neutral_cut_is_the_proportional_quantity():
    a = synthetic(held=150)
    b = synthetic(held=150, protect_strong=True, neutral=(OLD,))
    a.day = b.day = FIRST
    assert b.reductions() == a.reductions()

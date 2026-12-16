"""Checks the bot's numbers against the workbook itself.

The expected values are read straight from the Excel file with openpyxl, or are the sheet's own
Summary / Vendor payables tabs. None of the app's cleaning or calculation code is used to get them.
"""
import re
from collections import defaultdict
from datetime import datetime

import openpyxl
import pytest

from app.data import WORKBOOK, load, parse_date, write_db
from app.metrics import Ask, Metrics, safe_calc

MONTHS = {"Sep-2026": ("2026-09-01", "2026-09-30"), "Oct-2026": ("2026-10-01", "2026-10-31"), "Nov-2026": ("2026-11-01", "2026-11-30")}
OCT = MONTHS["Oct-2026"]


@pytest.fixture(scope="session")
def m():
    book = load()
    write_db(book)
    return Metrics(book)


@pytest.fixture(scope="session")
def wb():
    return openpyxl.load_workbook(WORKBOOK, data_only=True)


def raw(wb, sheet, header=1):
    rows = list(wb[sheet].iter_rows(min_row=header, values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def fact(r, label):
    return next(v for l, v, _ in r.facts if l == label)


def table(r, start):
    return next(t for t in r.tables if t.title.startswith(start))


def near(a, b):
    return a == pytest.approx(b, abs=0.011)


def summary_block(wb, title):
    """Rows of one block in the Summary tab, as {name: {column: value}}."""
    rows = list(wb["Summary"].iter_rows(values_only=True))
    i = next(n for n, r in enumerate(rows) if r[0] == title)
    head, out = rows[i + 1], {}
    for r in rows[i + 2:]:
        if r[0] is None:
            break
        out[r[0]] = dict(zip(head[1:], r[1:]))
    return out


# ---------- against the sheet's own Summary ----------
@pytest.mark.parametrize("by,title", [("outlet", "Net sales by outlet"), ("channel", "Net sales by channel")])
def test_sales_match_summary_every_month(m, wb, by, title):
    block = summary_block(wb, title)
    for month, (s, e) in MONTHS.items():
        r = m.sales(s, e, by)
        got = {row[0]: row[1] for row in r.tables[0].rows}
        assert len(got) == len(block) - 1
        for name, v in got.items():
            assert near(v, block[name][month]), (name, month)
        assert near(fact(r, "Net sales (after discounts, before GST)"), block["Total"][month])


def test_purchases_by_location_match_summary(m, wb):
    block = summary_block(wb, "Purchases by location (invoice total incl. GST)")
    rows = m.purchases(group_by="location").tables[0].rows
    assert len(rows) == len(block) - 1
    for name, total, paid, owed, n in rows:
        b = block[name]
        assert near(total, b["Invoice total"]) and near(paid, b["Paid"]) and near(owed, b["Balance due"]) and n == b["Invoices"]


def test_open_balances_match_summary(m, wb):
    b = {k: v["Amount"] for k, v in summary_block(wb, "Open balances as of 30 Nov 2026").items()}
    assert near(fact(m.vendor_dues(), "Total owed"), b["Vendor payables outstanding"])
    assert near(fact(m.catering_dues(), "Owed to us"), b["Catering receivable"])
    p = m.payout_problems()
    assert near(fact(p, "Never arrived: amount") + fact(p, "Not due yet: amount"), b["Aggregator payouts not yet received"])
    assert near(fact(p, "Arrived short: amount"), b["Aggregator short receipts"])
    assert near(fact(m.cash_if_paid(), "Bank balance"), b["Bank closing balance"])


def test_every_vendor_matches_payables_tab(m, wb):
    sheet = {r["Vendor ID"]: r for r in raw(wb, "Vendor payables", 3) if re.fullmatch(r"V\d+", str(r["Vendor ID"]))}
    r = m.vendor_dues()
    got = {row[1]: row for row in r.tables[0].rows}
    assert set(got) == {k for k, v in sheet.items() if v["Outstanding"] > 0}
    for vid, row in got.items():
        overdue = sum(v for k, v in sheet[vid].items() if k.startswith("Overdue"))
        assert near(row[2], sheet[vid]["Outstanding"]) and near(row[3], overdue), vid
    for label, col in (("Overdue 1-30 days", "Overdue 1-30 days"), ("Overdue 31-60 days", "Overdue 31-60 days"), ("Overdue 61-90 days", "Overdue 61-90 days")):
        assert near(fact(r, label), sum(v[col] for v in sheet.values()))


# ---------- against raw rows ----------
def zomato_october(wb):
    paid, sales, outlets = defaultdict(float), defaultdict(float), {}
    for o in raw(wb, "Outlets"):
        if o["Zomato restaurant ID"]:
            outlets[str(o["Zomato restaurant ID"]).split(".")[0]] = o["Outlet"]
    for p in raw(wb, "Aggregator payouts"):
        if p["Aggregator"] == "Zomato" and p["Payout date"].month == 10 and p["Amount received"] is not None:
            paid[outlets[str(p["Restaurant ID"]).split(".")[0]]] += p["Amount received"]
    for s in raw(wb, "Daily sales"):
        if s["Channel"] == "Zomato" and s["Month"] == "Oct-2026":
            sales[s["Outlet"]] += s["Net sales"]
    return paid, sales


def test_zomato_october_total_and_bank(m, wb):
    paid, sales = zomato_october(wb)
    r = m.payout_reconciliation("zomato", *OCT)
    bank = sum(b["Deposit (Cr)"] for b in raw(wb, "Bank statement") if b["Txn date"].month == 10 and "ZOMATO" in b["Narration"])
    assert near(fact(r, "Received in the bank"), sum(paid.values()))
    assert near(fact(r, "Received in the bank"), bank)
    assert near(fact(r, "Received in the bank"), 2300066.65)
    assert near(fact(r, "Zomato net sales in the period"), sum(sales.values()))
    assert fact(r, "Matches bank statement") == "Yes"


def test_zomato_october_gap_per_outlet(m, wb):
    paid, sales = zomato_october(wb)
    rows = table(m.payout_reconciliation("Zomato", *OCT), "Gap by outlet").rows
    assert len(rows) == 8
    for o, s, got, gap, *_ in rows:
        assert near(s, sales[o]) and near(got, paid[o]) and near(gap, sales[o] - paid[o])
    assert rows[0][0] == max(sales, key=lambda o: sales[o] - paid[o]) == "Whitefield"


@pytest.mark.parametrize("agg", ["Swiggy", "Zomato", None])
@pytest.mark.parametrize("month", MONTHS)
def test_payout_walk_adds_up(m, agg, month):
    """Sales + timing - each deduction - unpaid must land exactly on the cash received, overall and per outlet."""
    r = m.payout_reconciliation(agg, *MONTHS[month])
    v = dict(table(r, "From sales").rows)
    ks = list(v)
    assert near(v[ks[0]] + v[ks[1]], v["Orders covered by these payouts"])
    assert near(sum(v[k] for k in ks[2:8]), v["Payout expected"])
    assert near(sum(v[k] for k in ks[8:11]), v["Received in the bank"])
    rows = table(r, "Gap by outlet").rows
    for row in rows:
        assert near(row[3], row[5] + row[6] + row[7]), row[0]
    assert near(sum(x[3] for x in rows), fact(r, "Gap (sales minus received)"))


def test_weekly_order_value_equals_daily_sales(m):
    s, p = m.t["sales"], m.t["payouts"]
    for q in p.itertuples():
        d = s[(s.outlet == q.outlet) & (s.channel == q.aggregator) & s.date.between(q.period_from, q.period_to)]
        assert near(d.net.sum(), q.order_value), q.settlement_id


def test_best_outlet_november(m, wb):
    nov = {k: v["Nov-2026"] for k, v in summary_block(wb, "Net sales by outlet").items() if k != "Total"}
    r = m.outlet_ranking(*MONTHS["Nov-2026"])
    assert [x[0] for x in r.tables[0].rows] == sorted(nov, key=nov.get, reverse=True)
    assert r.tables[0].rows[0][0] == "Koramangala"
    oct_ = summary_block(wb, "Net sales by outlet")["Koramangala"]["Oct-2026"]
    assert near(r.tables[0].rows[0][5], 100 * (nov["Koramangala"] - oct_) / oct_)


def test_overdue_and_cash(m, wb):
    cut = datetime(2026, 11, 30)
    bills = [b for b in raw(wb, "Purchase invoices") if b["Balance due"] and b["Balance due"] > 0.005]
    overdue = [b for b in bills if b["Due date"] < cut]
    r = m.cash_if_paid("overdue")
    closing = [b["Balance"] for b in raw(wb, "Bank statement")][-1]
    assert near(fact(r, "Vendor payments"), sum(b["Balance due"] for b in overdue))
    assert fact(r, "Vendors paid") == len({b["Vendor ID"] for b in overdue})
    assert near(fact(r, "Balance after paying vendors"), closing - sum(b["Balance due"] for b in overdue))
    assert near(fact(m.cash_if_paid("all"), "Vendor payments"), sum(b["Balance due"] for b in bills))


def test_bank_balance_runs_without_a_break(m):
    b = m.t["bank"]
    run = b.balance.iloc[0] + (b.deposit - b.withdrawal).iloc[1:].cumsum()
    assert ((run - b.balance.iloc[1:]).abs() < 0.05).all()
    r = m.cash_flow(*OCT)
    sep = m.cash_flow(*MONTHS["Sep-2026"])
    assert near(fact(r, "Opening balance"), fact(sep, "Closing balance"))


def test_vendor_payments_tie_to_bank(m):
    b = m.t["bank"]
    assert near(b[b.kind == "Vendor payments"].withdrawal.sum(), m.t["bills"].paid.sum())
    assert near(b[b.kind == "Catering receipts"].deposit.sum(), m.t["catering"].received.sum())


def test_petty_cash_and_till(m, wb):
    p, v = raw(wb, "Petty cash"), raw(wb, "Cash-UPI variance")
    r = m.petty_cash()
    assert near(fact(r, "Petty cash spent"), sum(x["Amount"] for x in p))
    assert near(fact(r, "Amount without a bill"), sum(x["Amount"] for x in p if x["Bill available"] == "No"))
    assert near(sum(x[1] for x in r.tables[0].rows), sum(x["Amount"] for x in p))
    assert near(fact(m.till_differences(), "Net difference"), sum(x["Net difference"] for x in v))


def test_weekday_winner_is_per_day_not_total(m):
    """November has five Sundays and Mondays, so totals would name the wrong day."""
    assert fact(m.sales(*MONTHS["Nov-2026"], "weekday"), "Highest weekday").startswith("Saturday")


# ---------- messy input ----------
def test_text_dates():
    assert parse_date("02/09/26") == "2026-09-02" and parse_date("01-09-2026") == "2026-09-01" and parse_date("04 Sep 2026") == "2026-09-04"


@pytest.mark.parametrize("name", ["Malleswaram", "malleshwaram", "BLR07", "Maleshwaram"])
def test_outlet_spellings(m, name):
    assert m._outlet(name) == "Malleshwaram"


@pytest.mark.parametrize("call", [
    lambda m: m.sales("2026-12-01", "2026-12-31"), lambda m: m.sales("2025-10-01", "2025-10-31"), lambda m: m.sales(outlet="Mumbai"),
    lambda m: m.vendor_dues(vendor="Tata Steel"), lambda m: m.sales("2026-11-30", "2026-11-01"), lambda m: m.sales("2026-02-30"),
    lambda m: m.payout_reconciliation("Dunzo")])
def test_refuses_instead_of_guessing(m, call):
    with pytest.raises(Ask):
        call(m)


def test_partial_period_is_flagged(m):
    assert any("only runs from" in n for n in m.sales("2026-11-15", "2026-12-15").notes)


@pytest.mark.parametrize("sql", ["delete from sales", "drop table sales", "with x as (select 1) delete from sales", "select 1; delete from sales",
                                 "attach database 'x' as y", "pragma table_info(sales)"])
def test_sql_is_read_only(m, sql):
    with pytest.raises(Ask):
        m.query(sql)


def test_sources_point_at_real_rows(m, wb):
    """Adding up the cited Excel rows by hand gives the number in the answer."""
    r = m.vendor_dues(overdue_only=True)
    ws = wb["Purchase invoices"]
    col = [c.value for c in ws[1]].index("Balance due") + 1
    assert near(sum(ws.cell(x, col).value for x in r.sources[0].rows), fact(r, "Overdue amount"))
    r = m.payout_reconciliation("Zomato", *OCT)
    ws = wb["Aggregator payouts"]
    col = [c.value for c in ws[1]].index("Amount received") + 1
    assert near(sum(ws.cell(x, col).value or 0 for x in r.sources[0].rows), fact(r, "Received in the bank"))


def test_calc():
    assert near(safe_calc("₹23,00,066.65 - 100 * (2 + 1)"), 2299766.65)
    for bad in ("2**9999", "__import__('os')", "1/0", ""):
        with pytest.raises(Ask):
            safe_calc(bad)

"""Every number the bot can say is calculated here, in plain pandas, with the Excel rows it came from.

Each public method returns a Result. The AI picks a method and explains the Result; it never does the maths.
"""
from __future__ import annotations

import ast
import difflib
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd

from .data import DB_PATH, OUTLET_ALIASES, SHEET, Book, squash
from .fmt import day, inr, show


class Ask(Exception):
    """The request can't be answered as asked; the message says what to ask instead."""


@dataclass
class Table:
    title: str
    cols: list            # [(label, kind)]
    rows: list            # raw values


@dataclass
class Source:
    sheet: str
    rows: list            # Excel row numbers
    how: str              # filter and formula in plain words


@dataclass
class Result:
    title: str
    headline: str         # a complete, correct sentence, usable without the AI
    facts: list = field(default_factory=list)     # [(label, value, kind)]
    tables: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def for_ai(self, limit=12) -> dict:
        out = {"title": self.title, "headline": self.headline,
               "facts": {l: show(v, k) for l, v, k in self.facts}, "notes": self.notes}
        tables = []
        for t in self.tables:
            d = {"title": t.title, "columns": [c for c, _ in t.cols],
                 "rows": [[show(v, k) for v, (_, k) in zip(r, t.cols)] for r in t.rows[:limit]]}
            if len(t.rows) > limit:
                d["total_rows"] = len(t.rows)
                d["if_you_list_the_top_5"] = f"say '{len(t.rows) - 5} more in the PDF'"
            tables.append(d)
        out["tables"] = tables
        return out


def pct(a, b):
    return 100.0 * a / b if b else 0.0


def next_day(iso, n=1):
    return (date.fromisoformat(iso) + timedelta(days=n)).isoformat()


def same_days_last_month(lo: date, hi: date):
    """The window [lo, hi] moved back one month. Used only to estimate regular costs."""
    back = lambda d: (pd.Timestamp(d) - pd.DateOffset(months=1)).date().isoformat()
    return back(lo), back(hi)


CHANNELS = ["Dine-in", "Takeaway", "Swiggy", "Zomato", "Catering"]
AGGREGATORS = ["Swiggy", "Zomato"]


class Metrics:
    def __init__(self, book: Book):
        self.b, self.t, self.as_of, self.start = book, book.t, book.as_of, book.start
        self.outlet_names = [o for o in book.t["outlets"].outlet if o != "Central Kitchen"]

    # ---------- input checks ----------
    def _outlet(self, v):
        if not v or squash(v) in ("all", "alloutlets", "none"):
            return None
        k = squash(v)
        codes = {squash(c): o for c, o in zip(self.t["outlets"].code, self.t["outlets"].outlet)}
        hit = codes.get(k) or OUTLET_ALIASES.get(k)
        if not hit:
            near = difflib.get_close_matches(k, OUTLET_ALIASES, 1, 0.75)
            hit = OUTLET_ALIASES[near[0]] if near else None
        if not hit or hit not in self.outlet_names:
            raise Ask(f"No outlet called {v!r}. Outlets: {', '.join(self.outlet_names)}.")
        return hit

    def _pick(self, v, options, what):
        if not v or squash(v) in ("all", "both", "none"):
            return None
        for o in options:
            if squash(o) == squash(v):
                return o
        near = [o for o in options if squash(v) in squash(o)]
        if not near:
            near = difflib.get_close_matches(str(v), options, 1, 0.7)
        if len(near) == 1:
            return near[0]
        raise Ask(f"{'More than one' if near else 'No'} {what} matches {v!r}. Options: {', '.join(near or options)}.")

    def _location(self, v):
        locs = sorted(self.t["bills"].location.unique())
        return self._pick(OUTLET_ALIASES.get(squash(v), v) if v else v, locs, "location")

    def _category(self, v):
        return self._pick(v, sorted(self.t["bills"].category.unique()), "category")

    def _period(self, start, end):
        """Returns (start, end, notes). Refuses periods with no data instead of returning zero."""
        try:
            s = date.fromisoformat(start).isoformat() if start else self.start
            e = date.fromisoformat(end).isoformat() if end else self.as_of
        except ValueError:
            raise Ask("Dates must be real dates in YYYY-MM-DD form.")
        if s > e:
            raise Ask("The start date is after the end date.")
        if e < self.start or s > self.as_of:
            raise Ask(f"There is no data for {day(s)} to {day(e)}. The data runs from {day(self.start)} to {day(self.as_of)}.")
        notes = []
        if s < self.start or e > self.as_of:
            s, e = max(s, self.start), min(e, self.as_of)
            notes.append(f"The data only runs from {day(self.start)} to {day(self.as_of)}, so this covers {day(s)} to {day(e)}.")
        return s, e, notes

    def _asof(self, v):
        if not v:
            return self.as_of
        try:
            return date.fromisoformat(v).isoformat()
        except ValueError:
            raise Ask("as_of must be a date in YYYY-MM-DD form.")

    @staticmethod
    def _where(**kw):
        return ", ".join(f"{k} = {v}" for k, v in kw.items() if v)

    # ---------- sales ----------
    def sales(self, start=None, end=None, group_by="outlet", outlet=None, channel=None):
        s, e, notes = self._period(start, end)
        outlet, channel = self._outlet(outlet), self._pick(channel, CHANNELS, "channel")
        d = self.t["sales"]
        d = d[d.date.between(s, e)]
        if outlet:
            d = d[d.outlet == outlet]
        if channel:
            d = d[d.channel == channel]
        if d.empty:
            raise Ask("No sales rows match that.")
        keys = {"outlet": d.outlet, "channel": d.channel, "month": d.date.str[:7], "date": d.date,
                "weekday": pd.to_datetime(d.date).dt.day_name(), "total": None}
        if group_by not in keys:
            raise Ask(f"group_by must be one of {', '.join(keys)}.")
        net, orders = d.net.sum(), d.orders.sum()
        scope = " ".join(x for x in (outlet, channel) if x) or "All outlets"
        period = f"{day(s)} to {day(e)}"
        r = Result(f"Sales: {scope}, {period}",
                   f"{scope} net sales from {period} were {inr(net)} from {orders:,} orders.",
                   facts=[("Net sales (after discounts, before GST)", net, "inr"), ("Gross sales", d.gross.sum(), "inr"),
                          ("Discounts", d.discounts.sum(), "inr"), ("Loyalty redeemed", d.loyalty.sum(), "inr"),
                          ("Orders", orders, "int"), ("Average order value", net / orders if orders else 0, "inr")],
                   notes=notes)
        if group_by != "total":
            g = d.groupby(keys[group_by].rename("k")).agg(
                net=("net", "sum"), orders=("orders", "sum"), days=("date", "nunique")).reset_index()
            by_time = group_by in ("month", "date")
            g = g.sort_values("k" if by_time else "net", ascending=by_time)
            rows = [[x.k, x.net, pct(x.net, net), x.orders, x.net / x.orders if x.orders else 0, x.net / x.days]
                    for x in g.itertuples()]
            r.tables.append(Table(f"By {group_by}", [
                (group_by.title(), "date" if group_by == "date" else "text"), ("Net sales", "inr"), ("Share", "pct"),
                ("Orders", "int"), ("Average order", "inr"), ("Net sales per day", "inr")], rows))
            weekday = group_by == "weekday"
            # A month can have five Sundays and four Saturdays, so weekdays are ranked per day, not by total.
            g["rank"] = g.net / g.days if weekday else g.net
            per = " per day" if weekday else ""
            if weekday:
                rows.sort(key=lambda x: -x[5])
                notes.append("Weekdays are ranked by average sales per day, because some occur more often than others in the period.")
            if len(g) > 1:
                top, low = g.loc[g["rank"].idxmax()], g.loc[g["rank"].idxmin()]
                f = day if group_by == "date" else str
                r.facts += [(f"Highest {group_by}", f"{f(top.k)} ({inr(top['rank'])}{per})", "text"),
                            (f"Lowest {group_by}", f"{f(low.k)} ({inr(low['rank'])}{per})", "text")]
                r.headline += f" Highest {group_by}: {f(top.k)} at {inr(top['rank'])}{per}."
        cond = self._where(Outlet=outlet, Channel=channel)
        r.sources.append(Source("Daily sales", d.src_row.tolist(),
                                f"Sum of 'Net sales' where Date is {period}" + (f", {cond}" if cond else "")))
        return r

    def outlet_ranking(self, start=None, end=None):
        s, e, notes = self._period(start, end)
        d = self.t["sales"]
        cur = d[d.date.between(s, e)]
        # Compare a whole month with the whole month before, otherwise with the same number of days before.
        ds, de = date.fromisoformat(s), date.fromisoformat(e)
        pe = ds - timedelta(1)
        whole_month = ds.day == 1 and (de + timedelta(1)).day == 1 and (ds.year, ds.month) == (de.year, de.month)
        ps = pe.replace(day=1) if whole_month else pe - (de - ds)
        ps, pe = ps.isoformat(), pe.isoformat()
        has_prev = ps >= self.start
        prev = d[d.date.between(ps, pe)].groupby("outlet").net.sum() if has_prev else None
        rows = []
        for o, g in cur.groupby("outlet"):
            fees, n = (g.commission + g.gst_on_commission + g.penalties).sum(), g.net.sum()
            rows.append([o, n, fees, n - fees, g.orders.sum(), pct(n - prev[o], prev[o]) if has_prev else None])
        rows.sort(key=lambda r: -r[1])
        after_fees = max(rows, key=lambda r: r[3])
        period = f"{day(s)} to {day(e)}"
        r = Result(f"Outlet ranking, {period}",
                   f"{rows[0][0]} did best from {period} with net sales of {inr(rows[0][1])}, "
                   f"{inr(rows[0][1] - rows[1][1])} ahead of {rows[1][0]}.",
                   facts=[("Best by net sales", rows[0][0], "text"), ("Its net sales", rows[0][1], "inr"),
                          ("Lead over second place", rows[0][1] - rows[1][1], "inr"),
                          ("Best after Swiggy/Zomato fees", after_fees[0], "text"),
                          ("Its sales after those fees", after_fees[3], "inr")],
                   tables=[Table("Outlets", [("Outlet", "text"), ("Net sales", "inr"), ("Swiggy/Zomato fees", "inr"),
                                             ("Sales after fees", "inr"), ("Orders", "int"),
                                             ("Change vs previous period", "pct")], rows)],
                   sources=[Source("Daily sales", cur.src_row.tolist(),
                                   f"Sum of 'Net sales' by outlet where Date is {period}; "
                                   "fees = commission + GST on commission + penalties")],
                   notes=notes + ["'Best' means highest net sales. This is not profit: much of the food is bought "
                                  "centrally, so food cost can't be split by outlet from this data."])
        if has_prev:
            grow = max(rows, key=lambda r: r[5])
            r.facts += [("Best change vs previous period", grow[0], "text"), ("Its change", grow[5], "pct"),
                        ("Previous period", f"{day(ps)} to {day(pe)}", "text")]
            r.sources.append(Source("Daily sales", d[d.date.between(ps, pe)].src_row.tolist(),
                                    f"Previous period for the change: {day(ps)} to {day(pe)}"))
        return r

    # ---------- Swiggy / Zomato ----------
    def payout_reconciliation(self, aggregator=None, start=None, end=None, outlet=None):
        """Walks from sales in the period to cash received in the period. Every line is exact; nothing is a plug."""
        s, e, notes = self._period(start, end)
        agg, outlet = self._pick(aggregator, AGGREGATORS, "aggregator"), self._outlet(outlet)
        p, d = self.t["payouts"], self.t["sales"]
        p = p[p.payout_date.between(s, e)]
        d = d[d.date.between(s, e) & d.channel.isin([agg] if agg else AGGREGATORS)]
        if agg:
            p = p[p.aggregator == agg]
        if outlet:
            p, d = p[p.outlet == outlet], d[d.outlet == outlet]
        if p.empty:
            raise Ask(f"No payouts were due from {day(s)} to {day(e)}. Payouts are weekly; try a whole month.")
        who, period = agg or "Swiggy and Zomato", f"{day(s)} to {day(e)}"

        def walk(pp, dd):
            got, late = pp[pp.received.notna()], pp[pp.received.isna()]
            sales, covered = dd.net.sum(), pp.order_value.sum()
            x = dict(sales=sales, covered=covered, timing=covered - sales, commission=pp.commission.sum(),
                     gst=pp.gst_on_commission.sum(), penalties=pp.penalties.sum(), ads=pp.ads.sum(), tds=pp.tds.sum(),
                     expected=pp.expected.sum(), received=got.received.sum(), missing=late.expected.sum(),
                     short=(got.expected - got.received).sum())
            x["fees"] = x["commission"] + x["gst"] + x["penalties"] + x["ads"] + x["tds"]
            x["gap"], x["unpaid"] = sales - x["received"], x["missing"] + x["short"]
            return x

        w = walk(p, d)
        got = p[p.received.notna()]
        bank = self.t["bank"]
        credits = bank[bank.src_row.isin(got.bank_row.dropna())]
        ok = abs(credits.deposit.sum() - w["received"]) < 0.01
        shift = abs(w["timing"])
        timing = (f"Timing made the gap {inr(shift)} SMALLER: these payouts include more orders from before the period than they leave out at its end"
                  if w["timing"] > 0 else f"Timing added {inr(shift)} to the gap: the period's last orders are paid after it ends")
        r = Result(f"{who} payouts vs sales{', ' + outlet if outlet else ''}, {period}",
                   f"{who} paid {inr(w['received'])} from {period}{' for ' + outlet if outlet else ''}, against net sales of "
                   f"{inr(w['sales'])}: a gap of {inr(w['gap'])}. That is {inr(w['fees'])} of fees and deductions, {'minus' if w['timing'] > 0 else 'plus'} {inr(shift)} of payout timing"
                   f"{', plus ' + inr(w['unpaid']) + ' that was due but never paid' if w['unpaid'] > 0.01 else '. Everything that was due was paid in full'}.",
                   facts=[("Received in the bank", w["received"], "inr"), ("Matches bank statement", "Yes" if ok else "NO", "text"),
                          ("Payouts received", len(got), "int"), (f"{who} net sales in the period", w["sales"], "inr"),
                          ("Gap (sales minus received)", w["gap"], "inr"), ("Gap as share of sales", pct(w["gap"], w["sales"]), "pct"),
                          ("Total fees and deductions", w["fees"], "inr"),
                          ("Effect of timing", timing, "text"),
                          ("Fees as share of the orders covered", pct(w["fees"], w["covered"]), "pct"),
                          ("Due but not paid (total)", w["unpaid"], "inr")],
                   notes=notes + ["Payouts are weekly and arrive a few days after the week ends. So payouts in a month cover some "
                                  "orders from the month before, and the month's last orders are paid in the next month.",
                                  "Net sales are before GST. Swiggy and Zomato pay the 5% GST to the government themselves, "
                                  "so it is not part of the payout."])
        r.tables.append(Table("From sales to cash", [("Line", "text"), ("Amount", "inr")], [
            ["Net sales in the period", w["sales"]],
            ["Timing: orders paid in this period but sold outside it, minus the reverse", w["timing"]],
            ["Orders covered by these payouts", w["covered"]], ["Commission", -w["commission"]],
            ["GST on commission", -w["gst"]], ["Penalties", -w["penalties"]], ["Ads and promotions", -w["ads"]],
            ["TDS (tax deducted)", -w["tds"]], ["Payout expected", w["expected"]],
            ["Payouts that never arrived", -w["missing"]], ["Payouts that arrived short", -w["short"]],
            ["Received in the bank", w["received"]]]))
        if not outlet:
            rows = []
            for o in self.outlet_names:
                x = walk(p[p.outlet == o], d[d.outlet == o])
                rows.append([o, x["sales"], x["received"], x["gap"], pct(x["gap"], x["sales"]), x["fees"], -x["timing"], x["unpaid"]])
            rows.sort(key=lambda q: -q[3])
            r.facts += [("Biggest gap", rows[0][0], "text"), ("Biggest gap amount", rows[0][3], "inr"),
                        ("Biggest gap as share of sales", rows[0][4], "pct"),
                        ("Unpaid amount inside the biggest gap", rows[0][7], "inr")]
            r.tables.append(Table("Gap by outlet, biggest first (gap = fees + timing + due but not paid; minus timing makes the gap smaller)", [
                ("Outlet", "text"), ("Net sales", "inr"), ("Received", "inr"), ("Gap", "inr"), ("Gap %", "pct"),
                ("Fees", "inr"), ("Timing", "inr"), ("Due but not paid", "inr")], rows))
        bad = p[p.received.isna() | ((p.expected - p.received) > 0.01)]
        if len(bad):
            r.tables.append(self._bad_payouts(bad))
        cond = self._where(Aggregator=agg, Outlet=outlet)
        r.sources += [
            Source("Aggregator payouts", p.src_row.tolist(),
                   f"'Amount received' and deductions where Payout date is {period}" + (f", {cond}" if cond else "")),
            Source("Bank statement", credits.src_row.tolist(), "Each payout matched to its bank credit by UTR and amount"),
            Source("Daily sales", d.src_row.tolist(), f"'Net sales' where Date is {period}, {self._where(Channel=who, Outlet=outlet)}")]
        return r

    def _bad_payouts(self, bad):
        rows = []
        for q in bad.itertuples():
            got = 0 if pd.isna(q.received) else q.received
            rows.append([q.aggregator, q.outlet, q.period_from, q.period_to, q.payout_date, q.expected, got, q.expected - got,
                         "Never arrived" if pd.isna(q.received) else "Short", q.remarks if isinstance(q.remarks, str) else "-"])
        rows.sort(key=lambda x: -x[7])
        return Table("Payouts with a problem", [
            ("From", "text"), ("Outlet", "text"), ("Week start", "date"), ("Week end", "date"), ("Payout date", "date"),
            ("Expected", "inr"), ("Received", "inr"), ("Owed to us", "inr"), ("Problem", "text"), ("Remark in sheet", "text")], rows)

    def payout_problems(self, aggregator=None, outlet=None):
        agg, outlet = self._pick(aggregator, AGGREGATORS, "aggregator"), self._outlet(outlet)
        p = self.t["payouts"]
        if agg:
            p = p[p.aggregator == agg]
        if outlet:
            p = p[p.outlet == outlet]
        due, later = p[p.payout_date <= self.as_of], p[p.payout_date > self.as_of]
        miss, short = due[due.received.isna()], due[(due.expected - due.received) > 0.01]
        missing, sh = miss.expected.sum(), (short.expected - short.received).sum()
        bad = pd.concat([miss, short])
        scope = " ".join(x for x in (agg, outlet) if x)
        r = Result(f"Payout problems{', ' + scope if scope else ''}, as of {day(self.as_of)}",
                   f"As of {day(self.as_of)}, {len(miss)} {scope + ' ' if scope else ''}payouts worth {inr(missing)} never arrived "
                   f"and {len(short)} arrived short by {inr(sh)} in total.",
                   facts=[("Owed to us in total", missing + sh, "inr"), ("Never arrived: payouts", len(miss), "int"),
                          ("Never arrived: amount", missing, "inr"), ("Arrived short: payouts", len(short), "int"),
                          ("Arrived short: amount", sh, "inr"), ("Not due yet: payouts", len(later), "int"),
                          ("Not due yet: amount", later.expected.sum(), "inr")],
                   sources=[Source("Aggregator payouts", bad.src_row.tolist(),
                                   "'Payout expected' minus 'Amount received' where the payout date has passed")])
        if len(later):
            r.sources.append(Source("Aggregator payouts", later.src_row.tolist(), f"Payout date after {day(self.as_of)}: not due yet"))
        if len(bad):
            r.tables.append(self._bad_payouts(bad))
        return r

    # ---------- vendors ----------
    def _find_vendor(self, name):
        v = self.t["vendors"]
        if re.fullmatch(r"[Vv]\d+", name.strip()):
            hit = v[v.vendor_id == name.strip().upper()]
        else:
            skip = {"and", "co", "pvt", "ltd", "the", "sons", "vendor"}
            words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in skip]
            hit = v[v.vendor.map(lambda n: bool(words) and all(w in n.lower() for w in words))]
            if hit.empty:
                hit = v[v.vendor.isin(difflib.get_close_matches(name, v.vendor.tolist(), 3, 0.6))]
        if hit.empty:
            raise Ask(f"No vendor in the Vendors list matches {name!r}.")
        return hit

    def vendor_dues(self, overdue_only=False, vendor=None, category=None, location=None, as_of=None):
        on = self._asof(as_of)
        b, notes = self.t["bills"], []
        if vendor:
            hit = self._find_vendor(vendor)
            b = b[b.vendor_id.isin(hit.vendor_id)]
            if len(hit) > 1:
                notes.append(f"{len(hit)} vendors match {vendor!r}: {'; '.join(hit.vendor)}.")
        category, location = self._category(category), self._location(location)
        if category:
            b = b[b.category == category]
        if location:
            b = b[b.location == location]
        owed = b[b.balance > 0.005]
        if on > self.as_of:
            notes.append(f"Payments are only known up to {day(self.as_of)}. Anything paid after that is not in the sheet.")
        elif on < self.as_of:
            notes.append(f"Balances are as of {day(self.as_of)}; only the overdue test uses {day(on)}.")
        owed = owed.assign(late=(pd.Timestamp(on) - pd.to_datetime(owed.due_date)).dt.days)
        over = owed[owed.late > 0]
        use = over if overdue_only else owed
        rows = []
        for (vid, name), g in use.groupby(["vendor_id", "vendor"]):
            rows.append([name, vid, g.balance.sum(), g[g.late > 0].balance.sum(), len(g), int(max(g.late.max(), 0)), g.due_date.min()])
        rows.sort(key=lambda x: -x[2])
        total, ov, nv, nov = owed.balance.sum(), over.balance.sum(), owed.vendor_id.nunique(), over.vendor_id.nunique()
        scope = self._where(Vendor=vendor, Category=category, Location=location)
        head = (f"As of {day(on)}, {nov} vendors are overdue for {inr(ov)}" if overdue_only else
                f"As of {day(on)}, you owe {nv} vendors {inr(total)}; {inr(ov)} of it is overdue, to {nov} vendors")
        aged = lambda lo, hi: over[over.late.between(lo, hi)].balance.sum()
        r = Result("Overdue vendors" if overdue_only else "Vendor dues", head + (f" ({scope})." if scope else "."),
                   facts=[("As of", on, "date"), ("Total owed", total, "inr"), ("Vendors owed", nv, "int"),
                          ("Unpaid or part-paid bills", len(owed), "int"), ("Bills not paid at all", int((owed.paid == 0).sum()), "int"),
                          ("Part-paid bills", int((owed.paid > 0).sum()), "int"), ("Overdue amount", ov, "inr"),
                          ("Vendors overdue", nov, "int"), ("Not due yet", total - ov, "inr"),
                          ("Overdue 1-30 days", aged(1, 30), "inr"), ("Overdue 31-60 days", aged(31, 60), "inr"),
                          ("Overdue 61-90 days", aged(61, 90), "inr"), ("Overdue over 90 days", aged(91, 99999), "inr")],
                   notes=notes + ["A bill counts as overdue from the day after its due date."])
        r.tables.append(Table("Overdue vendors, largest first" if overdue_only else "Vendors owed, largest first", [
            ("Vendor", "text"), ("ID", "text"), ("Owed", "inr"), ("Overdue", "inr"), ("Bills", "int"),
            ("Most days late", "int"), ("Earliest due", "date")], rows))
        r.tables.append(Table("Bills, oldest due first", [
            ("Vendor", "text"), ("Bill no", "text"), ("Billed to", "text"), ("Total", "inr"), ("Paid", "inr"), ("Owed", "inr"),
            ("Due", "date"), ("Excel row", "int")],
            [[x.vendor, x.invoice_no, x.location, x.total, x.paid, x.balance, x.due_date, x.src_row]
             for x in use.sort_values("due_date").itertuples()]))
        r.sources.append(Source("Purchase invoices", use.src_row.tolist(), "'Invoice total' minus 'Amount paid'" +
                                (f" where Due date is before {day(on)}" if overdue_only else " where a balance is left") +
                                (f", {scope}" if scope else "")))
        return r

    def cash_if_paid(self, pay="overdue", within_days=7, as_of=None):
        """Bank balance before and after paying vendors, plus the regular costs coming up."""
        if pay not in ("overdue", "due_soon", "all"):
            raise Ask("pay must be overdue, due_soon or all.")
        on = self._asof(as_of)
        within_days = max(0, min(int(within_days), 60))
        bank, b, p = self.t["bank"], self.t["bills"], self.t["payouts"]
        last = bank.iloc[-1]
        owed = b[b.balance > 0.005]
        limit = {"overdue": on, "due_soon": next_day(on, within_days + 1), "all": "9999"}[pay]
        sel = owed[owed.due_date < limit].sort_values("due_date")
        amt, bal = sel.balance.sum(), float(last.balance)
        after = bal - amt
        what = {"overdue": "all overdue vendor bills", "all": "every unpaid vendor bill",
                "due_soon": f"all overdue bills and those due in the next {within_days} days"}[pay]
        # Regular costs in the 7 days after the statement ends, estimated from the same days a month earlier.
        w_end = next_day(self.as_of, 7)
        lo_p, hi_p = same_days_last_month(date.fromisoformat(next_day(self.as_of)), date.fromisoformat(w_end))
        reg = bank[bank.kind.isin(["Salaries", "Rent", "Electricity", "GST"]) & bank.date.between(lo_p, hi_p)]
        costs = reg.groupby("kind").withdrawal.sum()
        inc = p[(p.payout_date > self.as_of) & (p.payout_date <= w_end)]
        span = f"{day(next_day(self.as_of))} to {day(w_end)}"
        return Result("Cash if vendors are paid",
                      f"Paying {what} costs {inr(amt)} and takes the bank balance from {inr(bal)} to {inr(after)}.",
                      facts=[("Bank balance", bal, "inr"), ("Balance date", last.date, "date"), ("Vendor payments", amt, "inr"),
                             ("Vendors paid", sel.vendor_id.nunique(), "int"), ("Bills paid", len(sel), "int"),
                             ("Balance after paying vendors", after, "inr"), ("Share of balance used", pct(amt, bal), "pct"),
                             ("Still owed to vendors afterwards", owed.balance.sum() - amt, "inr")]
                      + [(f"ESTIMATE {k.lower()}, {span}, same as last month", v, "inr") for k, v in costs.items()]
                      + [("ESTIMATE total of those regular costs", costs.sum(), "inr")]
                      + [("ESTIMATE balance after vendors and those regular costs", after - costs.sum(), "inr"),
                         (f"Swiggy/Zomato payouts expected {span} (not counted above)", inc.expected.sum(), "inr")],
                      tables=[Table("Effect on cash", [("Line", "text"), ("Amount", "inr")], [
                                  ["Bank balance now", bal], ["Vendor payments", -amt], ["Balance after paying vendors", after],
                                  [f"Estimated regular costs, {span}", -costs.sum()], ["Estimated balance after those too", after - costs.sum()]]),
                              Table("Bills included, oldest first", [("Vendor", "text"), ("Bill no", "text"), ("Owed", "inr"), ("Due", "date")],
                                    [[x.vendor, x.invoice_no, x.balance, x.due_date] for x in sel.itertuples()])],
                      sources=[Source("Bank statement", [last.src_row], f"Closing balance on {day(last.date)}"),
                               Source("Purchase invoices", sel.src_row.tolist(), f"Unpaid balances: {what}"),
                               Source("Bank statement", reg.src_row.tolist(), f"Regular costs paid {day(lo_p)} to {day(hi_p)}, used as the estimate"),
                               Source("Aggregator payouts", inc.src_row.tolist(), f"'Payout expected' with payout date {span}")],
                      notes=[f"The bank statement ends on {day(self.as_of)}, so 'this week' means {span}.",
                             "Daily sales receipts are not counted, so the estimate is on the careful side."])

    # ---------- everything else ----------
    def cash_flow(self, start=None, end=None):
        s, e, notes = self._period(start, end)
        k = self.t["bank"]
        d = k[k.date.between(s, e) & (k.kind != "Opening balance")]
        inn, out = d.deposit.sum(), d.withdrawal.sum()
        close = float(k[k.date <= e].iloc[-1].balance)
        g = d.groupby("kind")[["deposit", "withdrawal"]].sum().reset_index()
        rows = sorted(([x.kind, x.deposit, x.withdrawal] for x in g.itertuples()), key=lambda x: -(x[1] + x[2]))
        period = f"{day(s)} to {day(e)}"
        return Result(f"Bank cash flow, {period}",
                      f"From {period}, {inr(inn)} came in and {inr(out)} went out, leaving {inr(close)} in the bank.",
                      facts=[("Opening balance", close - inn + out, "inr"), ("Money in", inn, "inr"), ("Money out", out, "inr"),
                             ("Net change", inn - out, "inr"), ("Closing balance", close, "inr")],
                      tables=[Table("By type", [("Type", "text"), ("In", "inr"), ("Out", "inr")], rows)], notes=notes,
                      sources=[Source("Bank statement", d.src_row.tolist(), "Deposits and withdrawals, grouped by what the narration says")])

    def catering_dues(self, overdue_only=False, client=None, as_of=None):
        on = self._asof(as_of)
        c = self.t["catering"]
        if client:
            c = c[c.client == self._pick(client, sorted(c.client.unique()), "client")]
        owed = c[c.balance > 0.005]
        over = owed[owed.due_date < on]
        use = over if overdue_only else owed
        rows = sorted(([x.client, x.invoice_no, x.outlet, x.balance, x.due_date, "Yes" if x.due_date < on else "No"]
                       for x in use.itertuples()), key=lambda x: x[4])
        return Result("Catering money owed to us",
                      f"As of {day(on)}, catering clients owe {inr(owed.balance.sum())} on {len(owed)} invoices; "
                      f"{inr(over.balance.sum())} on {len(over)} invoices is overdue.",
                      facts=[("Owed to us", owed.balance.sum(), "inr"), ("Invoices open", len(owed), "int"),
                             ("Overdue", over.balance.sum(), "inr"), ("Invoices overdue", len(over), "int")],
                      tables=[Table("Invoices, oldest due first", [("Client", "text"), ("Invoice", "text"), ("Outlet", "text"),
                                                                   ("Owed", "inr"), ("Due", "date"), ("Overdue", "text")], rows)],
                      sources=[Source("Catering invoices", use.src_row.tolist(), "'Invoice total' minus 'Amount received'")])

    def purchases(self, start=None, end=None, group_by="vendor", category=None, location=None):
        s, e, notes = self._period(start, end)
        b = self.t["bills"]
        b = b[b.invoice_date.between(s, e)]
        category, location = self._category(category), self._location(location)
        if category:
            b = b[b.category == category]
        if location:
            b = b[b.location == location]
        if group_by not in ("vendor", "category", "location", "month"):
            raise Ask("group_by must be vendor, category, location or month.")
        if b.empty:
            raise Ask("No purchase bills match that.")
        monthly = group_by == "month"
        key = b.invoice_date.str[:7] if monthly else b[group_by]
        g = b.groupby(key.rename("k")).agg(total=("total", "sum"), paid=("paid", "sum"), bal=("balance", "sum"),
                                           n=("src_row", "size")).reset_index()
        g = g.sort_values("k" if monthly else "total", ascending=monthly)
        cond, period = self._where(Category=category, Location=location), f"{day(s)} to {day(e)}"
        return Result(f"Purchases, {period}",
                      f"Purchase bills dated {period} total {inr(b.total.sum())} across {len(b)} bills, including GST.",
                      facts=[("Purchases including GST", b.total.sum(), "inr"), ("Purchases before GST", b.taxable.sum(), "inr"),
                             ("Bills", len(b), "int"), ("Paid so far", b.paid.sum(), "inr"), ("Still owed", b.balance.sum(), "inr")],
                      tables=[Table(f"By {group_by}", [(group_by.title(), "text"), ("Total", "inr"), ("Paid", "inr"), ("Owed", "inr"), ("Bills", "int")],
                                    [[x.k, x.total, x.paid, x.bal, x.n] for x in g.itertuples()])],
                      notes=notes, sources=[Source("Purchase invoices", b.src_row.tolist(),
                                                   f"'Invoice total' where Invoice date is {period}" + (f", {cond}" if cond else ""))])

    def till_differences(self, start=None, end=None, group_by="outlet", outlet=None):
        s, e, notes = self._period(start, end)
        v, outlet = self.t["cash_variance"], self._outlet(outlet)
        v = v[v.date.between(s, e)]
        if outlet:
            v = v[v.outlet == outlet]
        if group_by not in ("outlet", "cashier"):
            raise Ask("group_by must be outlet or cashier.")
        if v.empty:
            raise Ask("No cash or UPI differences match that.")
        rows = sorted(([k, g.cash_diff.sum(), g.upi_diff.sum(), g.net_diff.sum(), len(g)] for k, g in v.groupby(group_by)),
                      key=lambda x: x[3])
        c, u, n, period = v.cash_diff.sum(), v.upi_diff.sum(), v.net_diff.sum(), f"{day(s)} to {day(e)}"
        return Result(f"Cash and UPI differences, {period}",
                      f"Counted cash was {inr(c)} against the POS and UPI was {inr(u)}, a net difference of {inr(n)} over {len(v)} entries.",
                      facts=[("Cash difference", c, "inr"), ("UPI difference", u, "inr"), ("Net difference", n, "inr"),
                             ("Entries", len(v), "int"), ("Entries with no cashier remark", int(v.remarks.isna().sum()), "int")],
                      tables=[Table(f"By {group_by}, biggest net shortage first", [
                          (group_by.title(), "text"), ("Cash difference", "inr"), ("UPI difference", "inr"), ("Net", "inr"), ("Entries", "int")], rows)],
                      notes=notes + ["Negative means less money than the POS shows. Cash short with UPI over by the same amount usually "
                                     "means a UPI sale was rung up as cash, not missing money."],
                      sources=[Source("Cash-UPI variance", v.src_row.tolist(), "Counted or app amount minus POS amount")])

    def petty_cash(self, start=None, end=None, group_by="outlet", outlet=None):
        s, e, notes = self._period(start, end)
        v, outlet = self.t["petty_cash"], self._outlet(outlet)
        v = v[v.date.between(s, e)]
        if outlet:
            v = v[v.outlet == outlet]
        if group_by not in ("outlet", "item", "cashier"):
            raise Ask("group_by must be outlet, item or cashier.")
        if v.empty:
            raise Ask("No petty cash entries match that.")
        nb = v[v.has_bill != "Yes"]
        rows = sorted(([k, g.amount.sum(), len(g)] for k, g in v.groupby(group_by)), key=lambda x: -x[1])
        return Result(f"Petty cash, {day(s)} to {day(e)}",
                      f"Petty cash spending was {inr(v.amount.sum())} over {len(v)} payments; {len(nb)} of them, worth {inr(nb.amount.sum())}, have no bill.",
                      facts=[("Petty cash spent", v.amount.sum(), "inr"), ("Payments", len(v), "int"),
                             ("Payments without a bill", len(nb), "int"), ("Amount without a bill", nb.amount.sum(), "inr")],
                      tables=[Table(f"By {group_by}", [(group_by.title(), "text"), ("Spent", "inr"), ("Payments", "int")], rows)],
                      notes=notes, sources=[Source("Petty cash", v.src_row.tolist(), "Sum of 'Amount'")])

    def data_problems(self):
        iss = self.b.issues
        return Result("Data problems found", f"I found {len(iss)} kinds of problem in the sheet.",
                      facts=[("Kinds of problem", len(iss), "int")],
                      tables=[Table("Problems", [("Sheet", "text"), ("What", "text"), ("Amount", "inr")],
                                    [[i["sheet"], i["text"], i["amount"]] for i in iss])],
                      sources=[Source(i["sheet"], i["rows"], i["text"]) for i in iss])

    # ---------- open questions ----------
    MONEY = re.compile(r"net|gross|total|amount|paid|balance|received|expected|deposit|withdrawal|commission|penalt|sales|value|"
                       r"discount|owed|inr|cash|upi|card|gst|spend|avg|fees|ads|tds|taxable|loyalty|billed|short|gap", re.I)

    def query(self, sql, what="Custom query"):
        """One read-only SELECT over the clean tables. SQLite itself refuses anything else."""
        if not re.match(r"\s*(select|with)\b", sql, re.I):
            raise Ask("Only a single SELECT is allowed.")
        con = sqlite3.connect(f"{DB_PATH.as_uri()}?mode=ro", uri=True)
        used, steps = set(), [0]
        fine = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE)

        def allow(action, a, *_):
            if action == sqlite3.SQLITE_READ:
                used.add(a)
            return sqlite3.SQLITE_OK if action in fine else sqlite3.SQLITE_DENY

        def tick():
            steps[0] += 1
            return steps[0] > 2000          # stops runaway queries

        con.set_authorizer(allow)
        con.set_progress_handler(tick, 10000)
        try:
            cur = con.execute(sql)
            rows = cur.fetchmany(201)
            cols = [c[0] for c in cur.description]
        except (sqlite3.Error, sqlite3.Warning) as x:
            raise Ask(f"That query failed: {x}")
        finally:
            con.close()
        kinds = []
        for i, c in enumerate(cols):
            vals = [r[i] for r in rows if r[i] is not None]
            if not vals or not all(isinstance(v, (int, float)) for v in vals):
                kinds.append("text")
            elif re.search(r"pct|percent|share", c, re.I):
                kinds.append("pct")
            elif self.MONEY.search(c) and not re.search(r"count|orders|row|days|num|bills", c, re.I):
                kinds.append("inr")
            else:
                kinds.append("int" if all(float(v).is_integer() for v in vals) else "text")
        notes = ["This came from a one-off query, not one of the pre-tested calculations."]
        if len(rows) > 200:
            rows, notes = rows[:200], notes + ["Only the first 200 rows are included."]
        rows = [[round(v, 2) if isinstance(v, float) else v for v in r] for r in rows]
        head = f"{what}: {len(rows)} rows."
        if len(rows) == 1:
            head = f"{what}: " + ", ".join(f"{c} {show(v, k)}" for c, v, k in zip(cols, rows[0], kinds)) + "."
        return Result(what, head, tables=[Table(what, list(zip(cols, kinds)), rows)], notes=notes,
                      sources=[Source(SHEET[t], [], f"SQL: {' '.join(sql.split())}") for t in sorted(used) if t in SHEET])


def safe_calc(expr: str) -> float:
    """+ - * / and brackets only."""
    ops = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b}

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and type(n.value) in (int, float):
            return n.value
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        if isinstance(n, ast.BinOp) and type(n.op) in ops:
            return ops[type(n.op)](ev(n.left), ev(n.right))
        raise ValueError
    try:
        return float(ev(ast.parse(re.sub(r"[₹,]", "", expr).strip(), mode="eval")))
    except (ValueError, SyntaxError, ZeroDivisionError):
        raise Ask("calculate takes plain numbers with + - * / and brackets.")

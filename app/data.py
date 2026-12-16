"""Load the workbook, clean it without hiding anything, and keep every Excel row number.

Nothing is dropped or guessed silently: each fix is recorded in `issues`.
Derived columns (balances, differences) are recalculated here, then compared with the sheet.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
WORKBOOK = ROOT / "data" / "restaurant.xlsx"
DB_PATH = ROOT / "var" / "finance.db"

OUTLET_ALIASES = {
    "koramangala": "Koramangala", "kormangala": "Koramangala", "koramangla": "Koramangala",
    "indiranagar": "Indiranagar", "indiranagara": "Indiranagar",
    "hsr": "HSR Layout", "hsrlayout": "HSR Layout",
    "whitefield": "Whitefield", "whitefeild": "Whitefield",
    "jayanagar": "Jayanagar", "jayanagara": "Jayanagar",
    "jpnagar": "JP Nagar", "jpnagara": "JP Nagar",
    "malleshwaram": "Malleshwaram", "malleswaram": "Malleshwaram",
    "electroniccity": "Electronic City", "ecity": "Electronic City", "ec": "Electronic City",
}


def squash(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def parse_date(v):
    """Indian day-first dates. Text formats in the sheet: 01-09-2026, 02/09/26, 04 Sep 2026."""
    if v is None or (not isinstance(v, str) and pd.isna(v)):
        return None
    if isinstance(v, str):
        for f in ("%d-%m-%Y", "%d/%m/%y", "%d/%m/%Y", "%d %b %Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(v.strip(), f).strftime("%Y-%m-%d")
            except ValueError:
                pass
        raise ValueError(f"Unreadable date: {v!r}")
    return pd.Timestamp(v).strftime("%Y-%m-%d")


def id_str(v):
    return None if pd.isna(v) else re.sub(r"\.0$", "", str(v)).strip()


def bank_kind(n: str) -> str:
    n = n.upper()
    for pat, kind in (
        ("OPENING BALANCE", "Opening balance"), ("UPI SETTLEMENT", "UPI settlements"),
        ("MERCHANT SETTL", "Card settlements"), ("SWIGGY", "Swiggy payouts"), ("ZOMATO", "Zomato payouts"),
        ("CASH DEP", "Cash deposits"), ("SALARY", "Salaries"), ("SI-RENT", "Rent"),
        ("BESCOM", "Electricity"), ("GST CHALLAN", "GST"), ("CHGS-", "Bank charges"),
    ):
        if pat in n:
            return kind
    if re.match(r"(NEFT|IMPS|RTGS) CR-", n):
        return "Catering receipts"
    if re.match(r"(NEFT|IMPS|RTGS) DR-", n):
        return "Vendor payments"
    return "Other"


@dataclass
class Book:
    t: dict = field(default_factory=dict)      # table name -> DataFrame
    issues: list = field(default_factory=list)
    as_of: str = ""                            # last date in the bank statement
    start: str = ""

    def issue(self, topic, sheet, text, rows=(), amount=None):
        self.issues.append(dict(topic=topic, sheet=sheet, text=text, rows=[int(r) for r in rows], amount=amount))


SHEET = {  # table -> sheet name, used in source citations
    "sales": "Daily sales", "payouts": "Aggregator payouts", "bills": "Purchase invoices",
    "vendors": "Vendors", "catering": "Catering invoices", "petty_cash": "Petty cash",
    "cash_variance": "Cash-UPI variance", "bank": "Bank statement", "outlets": "Outlets",
}


def load(path: Path = WORKBOOK) -> Book:
    xl = pd.ExcelFile(path)
    book = Book()

    def read(sheet, cols):
        raw = xl.parse(sheet)
        missing = set(cols) - set(raw.columns)
        if missing:
            raise ValueError(f"Sheet {sheet!r} is missing columns: {sorted(missing)}")
        df = raw[list(cols)].rename(columns=cols)
        df.insert(0, "src_row", raw.index + 2)
        return df

    outlets = read("Outlets", {"Outlet code": "code", "Outlet": "outlet", "Format": "format", "Seats": "seats",
                               "Swiggy restaurant ID": "swiggy_id", "Zomato restaurant ID": "zomato_id",
                               "Outlet manager": "manager"})
    for c in ("swiggy_id", "zomato_id"):
        outlets[c] = outlets[c].map(id_str)
    codes = dict(zip(outlets.code.str.lower(), outlets.outlet))

    def outlet_name(v):
        k = squash(v)
        return codes.get(k) or OUTLET_ALIASES.get(k) or str(v).strip()

    def clean_outlets(df, sheet):
        fixed = df.outlet.map(outlet_name)
        bad = df[df.outlet != fixed]
        if len(bad):
            names = ", ".join(sorted(set(bad.outlet)))
            book.issue("outlet names", sheet, f"{len(bad)} rows name the outlet differently ({names}); "
                       "mapped to the Outlets list.", bad.src_row)
        unknown = set(fixed) - set(outlets.outlet)
        if unknown:
            raise ValueError(f"Unknown outlet in {sheet}: {unknown}")
        df["outlet"] = fixed

    sales = read("Daily sales", {
        "Date": "date", "Outlet": "outlet", "Channel": "channel", "Orders": "orders", "Gross sales": "gross",
        "Discounts": "discounts", "Loyalty redeemed": "loyalty", "Net sales": "net", "GST @5%": "gst",
        "Total billed": "billed", "Cash": "cash", "UPI": "upi", "Card": "card",
        "Aggregator commission": "commission", "GST on commission": "gst_on_commission", "Penalties": "penalties"})
    sales["date"] = sales.date.map(parse_date)
    clean_outlets(sales, "Daily sales")

    pay = read("Aggregator payouts", {
        "Settlement ID": "settlement_id", "Aggregator": "aggregator", "Restaurant ID": "restaurant_id",
        "Period from": "period_from", "Period to": "period_to", "Orders": "orders", "Net order value": "order_value",
        "Commission": "commission", "GST on commission (18%)": "gst_on_commission", "Penalties": "penalties",
        "Ads / promotions": "ads", "TDS 194-O": "tds", "Payout expected": "expected_sheet",
        "Payout date": "payout_date", "Amount received": "received", "UTR": "utr", "Status": "status",
        "Remarks": "remarks"})
    for c in ("period_from", "period_to", "payout_date"):
        pay[c] = pay[c].map(parse_date)
    ids = {**dict(zip(outlets.swiggy_id, outlets.outlet)), **dict(zip(outlets.zomato_id, outlets.outlet))}
    pay.insert(3, "outlet", pay.restaurant_id.map(id_str).map(ids))
    if pay.outlet.isna().any():
        raise ValueError("Payout with a restaurant ID that is not in Outlets")
    pay["expected"] = (pay.order_value - pay.commission - pay.gst_on_commission - pay.penalties - pay.ads - pay.tds).round(2)

    vendors = read("Vendors", {"Vendor ID": "vendor_id", "Vendor name": "vendor", "Category": "category",
                               "Status": "status", "GSTIN": "gstin", "Credit days": "credit_days"})
    bills = read("Purchase invoices", {
        "Vendor invoice no": "invoice_no", "Invoice date": "invoice_date", "Vendor ID": "vendor_id",
        "Vendor name (as on bill)": "name_on_bill", "Vendor GSTIN": "gstin", "Bill to": "location",
        "Category": "category", "Description": "description", "Taxable value": "taxable", "Invoice total": "total",
        "Due date": "due_date", "Amount paid": "paid", "Balance due": "balance_sheet", "Payment status": "status",
        "Payment ref": "payment_ref"})
    text_dates = bills[bills.invoice_date.map(lambda v: isinstance(v, str))]
    bills["invoice_date"] = bills.invoice_date.map(parse_date)
    bills["due_date"] = bills.due_date.map(parse_date)
    bills["invoice_no"] = bills.invoice_no.map(id_str)
    names = dict(zip(vendors.vendor_id, vendors.vendor))
    bills.insert(4, "vendor", bills.vendor_id.map(names))
    if bills.vendor.isna().any():
        raise ValueError("Bill with a vendor ID that is not in Vendors")
    bills["balance"] = (bills.total - bills.paid).round(2)
    if len(text_dates):
        terms = bills.vendor_id.map(dict(zip(vendors.vendor_id, vendors.credit_days)))
        due = pd.to_datetime(bills.invoice_date) + pd.to_timedelta(terms, unit="D")
        ok = (due.dt.strftime("%Y-%m-%d") == bills.due_date)[text_dates.index].sum()
        book.issue("dates", "Purchase invoices", f"{len(text_dates)} invoice dates are stored as text in mixed formats; "
                   f"read as day/month/year. {ok} of {len(text_dates)} agree with the due date and the vendor's credit days.",
                   text_dates.src_row)
    diff = bills[bills.name_on_bill.map(squash) != bills.vendor.map(squash)]
    if len(diff):
        book.issue("vendor names", "Purchase invoices", f"{len(diff)} bills spell the vendor's name differently from the "
                   "Vendors list; grouped by vendor ID instead of name.", diff.src_row)
    noref = bills[(bills.paid > 0) & bills.payment_ref.isna()]
    if len(noref):
        book.issue("payments", "Purchase invoices", f"{len(noref)} bills show a payment but have no payment reference, so "
                   "that payment can't be traced to the bank by reference.", noref.src_row, float(noref.paid.sum()))
    nogst = bills[bills.gstin.isna()]
    if len(nogst):
        book.issue("gst", "Purchase invoices", f"{len(nogst)} bills have no vendor GSTIN.", nogst.src_row, float(nogst.total.sum()))
    dup = bills[bills.duplicated(["vendor_id", "invoice_no"], keep=False)]
    if len(dup):
        book.issue("duplicates", "Purchase invoices", f"{len(dup)} bills repeat a vendor and invoice number.", dup.src_row, float(dup.total.sum()))

    cat = read("Catering invoices", {
        "Invoice no": "invoice_no", "Invoice date": "invoice_date", "Event date": "event_date", "Client": "client",
        "Billed by outlet": "outlet", "Pax": "pax", "Net": "net", "Invoice total": "total", "Due date": "due_date",
        "Amount received": "received", "Received on": "received_on", "Status": "status"})
    for c in ("invoice_date", "event_date", "due_date", "received_on"):
        cat[c] = cat[c].map(parse_date)
    clean_outlets(cat, "Catering invoices")
    cat["balance"] = (cat.total - cat.received.fillna(0)).round(2)

    petty = read("Petty cash", {"Date": "date", "Outlet": "outlet", "Item": "item", "Paid to": "paid_to",
                                "Amount": "amount", "Bill available": "has_bill", "Paid by (cashier)": "cashier"})
    petty["date"] = petty.date.map(parse_date)
    clean_outlets(petty, "Petty cash")
    nobill = petty[petty.has_bill != "Yes"]
    if len(nobill):
        book.issue("petty cash", "Petty cash", f"{len(nobill)} petty cash payments have no bill.", nobill.src_row, float(nobill.amount.sum()))

    var = read("Cash-UPI variance", {
        "Date": "date", "Outlet": "outlet", "Cashier": "cashier", "Cash as per POS": "cash_pos", "UPI as per POS": "upi_pos",
        "Cash counted at closing": "cash_counted", "UPI as per payment app report": "upi_app", "Cashier remarks": "remarks"})
    var["date"] = var.date.map(parse_date)
    clean_outlets(var, "Cash-UPI variance")
    var["cash_diff"] = (var.cash_counted - var.cash_pos).round(2)
    var["upi_diff"] = (var.upi_app - var.upi_pos).round(2)
    var["net_diff"] = (var.cash_diff + var.upi_diff).round(2)

    bank = read("Bank statement", {"Txn date": "date", "Narration": "narration", "Ref no": "ref",
                                   "Withdrawal (Dr)": "withdrawal", "Deposit (Cr)": "deposit", "Balance": "balance"})
    bank["date"] = bank.date.map(parse_date)
    bank[["withdrawal", "deposit"]] = bank[["withdrawal", "deposit"]].fillna(0.0)
    bank["kind"] = bank.narration.map(bank_kind)
    other = bank[bank.kind == "Other"]
    if len(other):
        book.issue("bank", "Bank statement", f"{len(other)} bank lines could not be categorised.", other.src_row)

    # Tie each payout to its bank credit by UTR and amount.
    credits = {m.group(1): (r.src_row, r.deposit) for r in bank.itertuples()
               if (m := re.search(r"CR-(?:SWIGGY|ZOMATO) LIMITED-(\w+)", str(r.narration)))}
    pay["bank_row"] = [credits.get(u, (None, 0))[0] for u in pay.utr]
    matched = [abs(credits.get(u, (0, -1))[1] - r) < 0.01 for u, r in zip(pay.utr, pay.received)]
    pay["bank_matched"] = matched
    unmatched = pay[pay.received.notna() & ~pay.bank_matched]
    if len(unmatched):
        book.issue("payouts", "Aggregator payouts", f"{len(unmatched)} payouts marked received do not match a bank credit.", unmatched.src_row)

    book.as_of, book.start = bank.date.max(), sales.date.min()
    due = pay[(pay.payout_date <= book.as_of)]
    missing, short = due[due.received.isna()], due[(due.expected - due.received.fillna(due.expected)) > 0.01]
    if len(missing):
        book.issue("payouts", "Aggregator payouts", f"{len(missing)} payouts past their payout date never arrived.", missing.src_row, float(missing.expected.sum()))
    if len(short):
        book.issue("payouts", "Aggregator payouts", f"{len(short)} payouts arrived short.", short.src_row, float((short.expected - short.received).sum()))

    for name, a, b, df in (("payout expected", "expected", "expected_sheet", pay), ("balance due", "balance", "balance_sheet", bills)):
        off = df[(df[a] - df[b]).abs() > 0.05]
        if len(off):
            book.issue("totals", "", f"{len(off)} {name} values differ from our recalculation.", off.src_row)

    book.t = dict(outlets=outlets, sales=sales, payouts=pay.drop(columns="expected_sheet"), vendors=vendors,
                  bills=bills.drop(columns="balance_sheet"), catering=cat, petty_cash=petty, cash_variance=var, bank=bank)
    return book


def write_db(book: Book, path: Path = DB_PATH) -> Path:
    """Same clean tables in SQLite, for read-only ad-hoc questions."""
    path.parent.mkdir(exist_ok=True)
    con = sqlite3.connect(path)
    with con:
        for name, df in book.t.items():
            df.to_sql(name, con, if_exists="replace", index=False)
    con.close()
    return path


if __name__ == "__main__":
    b = load()
    print({k: len(v) for k, v in b.t.items()}, b.start, b.as_of)
    for i in b.issues:
        print("-", i["sheet"], "|", i["text"], i["amount"] or "")

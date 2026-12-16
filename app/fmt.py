"""Number and date formatting. The AI only ever sees numbers already formatted here."""
from datetime import datetime


def inr(v) -> str:
    """Indian grouping: 2300066.65 -> ₹23,00,066.65"""
    v = round(float(v), 2) + 0.0
    sign, v = ("-" if v < 0 else ""), abs(v)
    whole, paise = f"{v:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while head:
            parts.insert(0, head[-2:])
            head = head[:-2]
        whole = ",".join(parts + [tail])
    return f"{sign}₹{whole}" + ("" if paise == "00" else f".{paise}")


def day(iso) -> str:
    return "" if not isinstance(iso, str) else f"{datetime.strptime(iso, '%Y-%m-%d'):%d %b %Y}".lstrip("0")


def show(v, kind) -> str:
    if v is None or (isinstance(v, float) and v != v):
        return "-"
    if kind == "inr":
        return inr(v)
    if kind == "pct":
        return f"{v:.1f}%"
    if kind == "int":
        return f"{int(round(v)):,}"
    if kind == "date":
        return day(v)
    return str(v)


def row_ranges(rows) -> str:
    """[4, 5, 6, 9] -> '4-6, 9'"""
    out, rows = [], sorted(set(int(r) for r in rows))
    i = 0
    while i < len(rows):
        j = i
        while j + 1 < len(rows) and rows[j + 1] == rows[j] + 1:
            j += 1
        out.append(str(rows[i]) if i == j else f"{rows[i]}-{rows[j]}")
        i = j + 1
    return ", ".join(out)

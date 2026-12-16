"""Number guard: every figure in a reply must already exist in a calculation result.

It catches invented, mistyped or mentally-calculated numbers. It does not prove the number has the right
label next to it; the tests and the 'Show source' button cover that side.
"""
import re

MON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?"
       r"|nov(?:ember)?|dec(?:ember)?)")
DAY = r"(?:3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?"
IGNORE = re.compile(
    r"\b20\d\d-\d{2}(?:-\d{2})?\b"                                                        # 2026-10-01
    rf"|(?<![₹\d,.])\b{DAY}(?:\s*(?:-|–|to|and)\s*{DAY})?\s+{MON}\b(?:,?\s+20\d\d\b)?"     # 1-7 Dec 2026
    rf"|\b{MON}\s+{DAY}\b(?![\d,.]*\d|\s*(?:%|percent|lakh|lac|crore|cr\b|k\b))(?:,?\s+20\d\d\b)?(?=\s*(?:[,.;:)]|to\b|-|–|$))"  # Nov 30, 2026
    r"|(?<!₹)(?<!₹ )(?<![\d,.])\b20[23]\d\b(?![,.]?\d|\s*(?:%|lakh|crore|orders|vendors|bills))"  # 2026
    r"|\b(?!(?:rs|inr)\d)(?=[\w/-]*\d)[A-Za-z][\w/-]*\b"                                                    # V043, NO/CAT/260109
    r"|^\s*\d{1,2}[.)](?=\s)",                                                              # list numbering
    re.I | re.M)
NUMBER = re.compile(r"(₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)\s*(lakhs?|lacs?|crores?|cr|k|l|%|percent)?(?![A-Za-z\d])", re.I)
SCALE = {"lakh": 1e5, "lac": 1e5, "l": 1e5, "crore": 1e7, "cr": 1e7, "k": 1e3}


def numbers(text):
    """[(as written, value, rounding allowed)]"""
    out = []
    for m in NUMBER.finditer(IGNORE.sub(" ", text)):
        digits, unit = m.group(2).rstrip(",").replace(",", ""), (m.group(3) or "").lower().rstrip("s")
        scale = SCALE.get(unit, 1)
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        out.append((m.group(0).strip(), float(digits) * scale, 0.5 * 10 ** -decimals * scale))
    return out


def unsupported(reply, evidence):
    """Figures in `reply` that match nothing in `evidence` (text). Signs are ignored; honest rounding is fine."""
    known = [v for _, v, _ in numbers(evidence)]
    bad = []
    for written, v, tol in numbers(reply):
        # Rounding 1.28 lakh from 1,28,473 is fine; calling 1.4 lakh "1 lakh" is not.
        if not any(abs(k - v) <= tol + 1e-6 and abs(k - v) <= max(0.02 * abs(k), 1e-6) for k in known):
            bad.append(written)
    return bad

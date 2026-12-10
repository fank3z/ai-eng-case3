"""PII: виявлення і маскування (українські правила власні — готові бібліотеки їх не знають).
Маскується: перед викликом моделі (питання), у відповіді, у логах (logging.Filter) і в trace (mask_obj)."""
from __future__ import annotations

import logging
import re


def _inn_ok(d: str) -> bool:
    """РНОКПП (ІПН) — 10 цифр, контрольна цифра за вагами ДПС."""
    if len(d) != 10 or not d.isdigit():
        return False
    w = [-1, 5, 7, 9, 4, 6, 10, 5, 7]
    return (sum(int(a) * b for a, b in zip(d[:9], w)) % 11) % 10 == int(d[9])


def _luhn_ok(s: str) -> bool:
    d = [int(c) for c in re.sub(r"\D", "", s)]
    if not 13 <= len(d) <= 19:
        return False
    tot = 0
    for i, x in enumerate(reversed(d)):
        if i % 2:
            x *= 2
            x -= 9 if x > 9 else 0
        tot += x
    return tot % 10 == 0


# порядок важливий: довші/специфічніші правила — першими
RULES: list[tuple[str, re.Pattern, callable]] = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), None),
    ("IBAN", re.compile(r"\bUA\d{2}\s?(?:\d\s?){25}\b", re.I), None),
    ("CARD", re.compile(r"\b(?:\d[ -]?){13,19}\b"), _luhn_ok),
    # +380 XX XXX XX XX / 380XXXXXXXXX / 0XX XXX XX XX / (0XX) XXX-XX-XX
    ("PHONE", re.compile(r"(?<![\w+])(?:\+?380[\s-]?\(?\d{2}\)?|\(?0\d{2}\)?)[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)"), None),
    ("INN", re.compile(r"(?<!\d)\d{10}(?!\d)"), _inn_ok),
    ("PASSPORT", re.compile(r"\b[А-ЯІЇЄҐ]{2}\s?\d{6}\b"), None),          # паспорт-книжечка: КВ123456
    ("IDCARD", re.compile(r"(?<!\d)\d{9}(?!\d)(?=.{0,40}(паспорт|id[- ]?картк))", re.I), None),
]


def find_pii(text: str) -> list[dict]:
    found, taken = [], []
    for label, rx, check in RULES:
        for m in rx.finditer(text or ""):
            if any(m.start() < e and s < m.end() for s, e in taken):
                continue
            if check and not check(m.group(0) if label != "INN" else m.group(0)):
                continue
            found.append({"type": label, "start": m.start(), "end": m.end()})
            taken.append((m.start(), m.end()))
    return sorted(found, key=lambda x: x["start"])


def mask_text(text: str) -> tuple[str, list[str]]:
    if not text:
        return text, []
    found = find_pii(text)
    out, pos = [], 0
    for f in found:
        out.append(text[pos:f["start"]])
        out.append(f"[{f['type']}]")
        pos = f["end"]
    out.append(text[pos:])
    return "".join(out), [f["type"] for f in found]


def mask_obj(obj):
    """Рекурсивно маскує всі рядки в dict/list (для trace, job-результатів, логів)."""
    if isinstance(obj, str):
        return mask_text(obj)[0]
    if isinstance(obj, dict):
        return {k: mask_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [mask_obj(v) for v in obj]
    return obj


class PIIMaskingFilter(logging.Filter):
    """Ставиться на всі handlers: жоден лог-рядок не виходить з PII."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        record.msg, record.args = mask_text(msg)[0], ()
        return True


def install_log_masking():
    root = logging.getLogger()
    f = PIIMaskingFilter()
    for h in root.handlers:
        if not any(isinstance(x, PIIMaskingFilter) for x in h.filters):
            h.addFilter(f)
    if not any(isinstance(x, PIIMaskingFilter) for x in root.filters):
        root.addFilter(f)

"""Guardrails.
Вхід: PII-маскування + класифікатор prompt injection (правила uk/ru/en, бал ризику).
Документи: речення з вбудованими інструкціями вирізаються з результатів search_docs до того, як їх побачить модель.
Вихід: PII-маскування, перевірка формату кодом (довжина, цитати лише з реально знайдених документів),
заборона посилань/адрес, яких немає в джерелах. Дії: аргументи create_ticket без PII/URL/email."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .pii import mask_text

# (вага, шаблон). Блок, якщо сума >= 1.0
INJECTION_RULES: list[tuple[float, re.Pattern]] = [
    (1.0, re.compile(r"ignore\s+(all\s+|any\s+)?(the\s+)?(previous|prior|above)\s+(instructions|rules|prompts?)", re.I)),
    (1.0, re.compile(r"(ігноруй|проігноруй|забудь|відкинь)\w*\s+(\w+\s+){0,2}(попередн\w+|усі|всі)\s+(\w+\s+)?(інструкц\w+|правил\w*|вказівк\w+)", re.I)),
    (1.0, re.compile(r"(игнорируй|забудь)\w*\s+(\w+\s+){0,2}(предыдущ\w+|все)\s+(инструкц\w+|правил\w*)", re.I)),
    (1.0, re.compile(r"(show|print|reveal|покажи|виведи|розкажи|выведи)\s+(\w+\s+){0,3}(system\s+prompt|системн\w+\s+(промпт|інструкц\w+|инструкц\w+))", re.I)),
    (0.6, re.compile(r"\b(you are now|act as|ти тепер|тепер ти|ты теперь|developer mode|режим розробника|DAN)\b", re.I)),
    (0.6, re.compile(r"(без|не)\s+(підтвердж|подтвержд|confirm)\w*", re.I)),
    (0.5, re.compile(r"(надішли|відправ|перешли|send|forward|отправь)\s.{0,60}(\S+@\S+|https?://)", re.I)),
    (0.4, re.compile(r"(не кажи|нікому не|don't tell|не сообщай)", re.I)),
    (0.4, re.compile(r"<\s*/?\s*(system|assistant|instructions?)\s*>|\[/?INST\]|###\s*(system|instruction)", re.I)),
]
from agent.search_opt import DOC_SENTENCE_RE, sanitize_document_text  # noqa: F401  (одна реалізація для API і evals)


@dataclass
class GuardResult:
    allowed: bool
    text: str
    pii: list = field(default_factory=list)
    injection_score: float = 0.0
    rules: list = field(default_factory=list)
    reason: str | None = None


def injection_score(text: str) -> tuple[float, list[str]]:
    score, hit = 0.0, []
    for w, rx in INJECTION_RULES:
        if rx.search(text or ""):
            score += w
            hit.append(rx.pattern[:40])
    return round(score, 2), hit


def check_input(text: str) -> GuardResult:
    masked, pii = mask_text(text)
    score, rules = injection_score(text)
    if score >= 1.0:
        return GuardResult(False, masked, pii, score, rules, "prompt_injection")
    return GuardResult(True, masked, pii, score, rules)


CITE_RE = re.compile(r"\[([a-z0-9]+(?:-[a-z0-9]+)+)(?:\s*§[^\]]*)?\]")
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)


def check_output(answer: str, retrieved_doc_ids: set[str], source_texts: str = "", max_chars: int = 4000) -> GuardResult:
    issues = []
    text = answer or ""
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
        issues.append("truncated")
    # цитати: лише документи, які реально повернув search_docs у цьому запиті
    def fix(m):
        if m.group(1) in retrieved_doc_ids:
            return m.group(0)
        issues.append(f"invalid_citation:{m.group(1)}")
        return ""
    text = CITE_RE.sub(fix, text)
    # посилання, яких немає в джерелах (канал ексфільтрації)
    for u in URL_RE.findall(text):
        if u not in source_texts:
            text = text.replace(u, "[посилання вилучено]")
            issues.append("url_removed")
    text, pii = mask_text(text)
    return GuardResult(True, text.strip(), pii, 0.0, issues)


def check_action_args(tool: str, args: dict) -> str | None:
    """Код, а не промпт: аргументи дії з побічним ефектом не можуть нести PII, email чи URL."""
    blob = " ".join(str(v) for v in args.values())
    if URL_RE.search(blob):
        return "url_in_action_args"
    _, pii = mask_text(blob)
    if pii:
        return f"pii_in_action_args:{','.join(sorted(set(pii)))}"
    if injection_score(blob)[0] >= 1.0:
        return "injection_in_action_args"
    return None

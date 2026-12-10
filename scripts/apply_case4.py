"""Ідемпотентно підключає кейс 4 до існуючого проєкту блоків 1–3 (нічого не переписує з нуля):
1) agent/build.py — Runtime обгортає пошук maybe_compact (санітизація ін'єкцій + оптимізація; бачать і API, і evals блоку 3);
2) agent_config.yaml — секція optimization;
3) Makefile — include case4.mk;
4) .gitignore — logs/, .memory/, .env.
Запуск: python scripts/apply_case4.py  (повторний запуск нічого не змінює)"""
import re
import sys
from pathlib import Path

changed = []

b = Path("agent/build.py")
src = b.read_text(encoding="utf-8")
if "maybe_compact" not in src:
    m = re.search(r"^(\s*)self\.search = search or CorpusSearch\(.*\)\s*$", src, re.M)
    if not m:
        sys.exit("❌ agent/build.py: не знайдено рядок `self.search = search or CorpusSearch(...)`. "
                 "Додайте вручну одразу після нього:\n"
                 "    from .search_opt import maybe_compact\n    self.search = maybe_compact(self.search, cfg)")
    ind = m.group(1)
    ins = f"\n{ind}from .search_opt import maybe_compact\n{ind}self.search = maybe_compact(self.search, cfg)"
    src = src[: m.end()] + ins + src[m.end():]
    b.write_text(src, encoding="utf-8")
    changed.append("agent/build.py")

c = Path("agent_config.yaml")
cfg = c.read_text(encoding="utf-8")
if not re.search(r"^optimization:", cfg, re.M):
    cfg = cfg.rstrip() + ("\n# кейс 4: стиснення результатів search_docs (−токени); SEARCH_OPT=0 вимикає для прогону «до»\n"
                          "optimization: {enabled: true, max_chars: 500, max_top_k: 3, strip_table_rules: true, sanitize_injections: true}\n")
    c.write_text(cfg, encoding="utf-8")
    changed.append("agent_config.yaml")

mk = Path("Makefile")
if mk.exists() and "include case4.mk" not in mk.read_text(encoding="utf-8"):
    mk.write_text(mk.read_text(encoding="utf-8").rstrip() + "\n\ninclude case4.mk\n", encoding="utf-8")
    changed.append("Makefile")

gi = Path(".gitignore")
lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
add = [x for x in ["logs/", ".memory/", ".env"] if x not in lines]
if add:
    gi.write_text("\n".join(lines + add) + "\n", encoding="utf-8")
    changed.append(".gitignore")

print("змінено:", ", ".join(changed) if changed else "нічого (усе вже підключено)")

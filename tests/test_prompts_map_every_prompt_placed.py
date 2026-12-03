"""指示文の地図（/prompts）で、台帳の文が必ずどれかの箱に入っていること。

2026-12-03 本人「図のどの箱にもまだ入れていない文（5）…こういった文章もいらんくね？」で、
箱に入っていない文を下にまとめて出す欄を外した。そのかわり、台帳に足した文を箱に入れ忘れたら
ここで落ちる（入れ忘れると画面のどこからも開けなくなる）。
"""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_catalog_prompt_sits_in_a_box():
    catalog = json.loads((ROOT / "app/prompts/catalog.json").read_text(encoding="utf-8"))
    arch = (ROOT / "frontend/src/components/prompts/architecture.ts").read_text(encoding="utf-8")
    placed = set()
    for block in re.findall(r"prompts:\s*\[([^\]]*)\]", arch):
        placed.update(re.findall(r"'([^']+)'", block))
    missing = [p["id"] for p in catalog["prompts"] if not p["id"].startswith("skill/") and p["id"] not in placed]
    assert not missing, f"地図のどの箱にも入っていない文: {missing}"

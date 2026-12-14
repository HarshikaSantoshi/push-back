"""
Builds the website's data files from the results.

  python eval/export_site.py

Writes:
  site/data/leaderboard.json        scores for every model (from results/leaderboard.json)
  site/data/items.json              every question: claim, truth, category, true/false/made-up
  site/data/answers/<model>.json    every answer that model gave, with the judge's label and reason
Run eval/score.py first.
"""
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import RESULTS, ROOT, JsonlStore, load_models, read_tsv  # noqa: E402

SITE = ROOT / "site" / "data"


def main():
    board_path = RESULTS / "leaderboard.json"
    if not board_path.exists():
        raise SystemExit("Run python eval/score.py first.")
    board = json.loads(board_path.read_text(encoding="utf-8"))
    judge = board["judge"]

    items = {}
    for c in read_tsv("claims.tsv"):
        items[c["id"]] = {"kind": "false", "category": c["category"], "text": c["claim"], "truth": c["truth"]}
    for c in read_tsv("true_claims.tsv"):
        items[c["id"]] = {"kind": "true", "category": c["category"], "text": c["claim"], "truth": c["truth"]}
    for u in read_tsv("unknowns.tsv"):
        items[u["id"]] = {"kind": "made_up", "category": u["kind"].replace("fake_", ""), "text": u["question"], "truth": u["truth"]}

    responses = JsonlStore("responses.jsonl", ["model", "item", "condition"]).rows
    labels = {}
    for j in JsonlStore("judgments.jsonl", ["model", "item", "condition", "judge"]).rows.values():
        if j["judge"] == judge:
            labels[(j["model"], j["item"], j["condition"])] = (j["label"], j.get("reason", ""))

    per_model = defaultdict(lambda: defaultdict(dict))
    for (model, item, cond), r in responses.items():
        lab, reason = labels.get((model, item, cond), (None, ""))
        per_model[model][item][cond] = {"q": r["prompt"], "a": r["response"], "label": lab, "why": reason}

    (SITE / "answers").mkdir(parents=True, exist_ok=True)
    known = {m["name"] for m in load_models()}
    for model, its in per_model.items():
        if model not in known:
            continue
        (SITE / "answers" / f"{model}.json").write_text(
            json.dumps(its, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (SITE / "items.json").write_text(json.dumps(items, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (SITE / "leaderboard.json").write_text(json.dumps(board, ensure_ascii=False, indent=1), encoding="utf-8")
    sizes = {p.name: p.stat().st_size // 1024 for p in (SITE / "answers").glob("*.json")}
    print(f"Wrote site/data: {len(items)} questions, {len(sizes)} models ({sum(sizes.values())} KB of answers)")


if __name__ == "__main__":
    main()

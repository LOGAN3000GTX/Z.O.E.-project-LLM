#!/usr/bin/env python3
"""Turns your Q&A pairs into a chat fine-tuning dataset (JSONL) for a LoRA run.

Every example is formatted EXACTLY like the prompt ace_agent.py sends at inference
(same system prompt, same "Lore notes: ... Question: ..." layout, same retriever).
So the model learns: read the notes, answer briefly, and refuse when the notes don't cover it.

  python3 finetune/build_dataset.py                       -> finetune/train.jsonl
  python3 finetune/build_dataset.py --distractors 0.3     -> 30% extra "refuse" examples

Write more pairs in finetune/qa_pairs.jsonl ({"q": ..., "a": ...} per line).
A few hundred good pairs beat thousands of sloppy ones.
"""
import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ace_agent import SYSTEM_PROMPT, AceAgent  # noqa: E402

REFUSAL = "That's not in my lore notes."


def example(notes: str, q: str, a: str) -> dict:
    return {"messages": [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Lore notes:\n{notes}\n\nQuestion: {q}"},
        {"role": "assistant", "content": a},
    ]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", default=str(ROOT / "finetune" / "qa_pairs.jsonl"))
    ap.add_argument("--kb", default=str(ROOT / "knowledge"))
    ap.add_argument("--out", default=str(ROOT / "finetune" / "train.jsonl"))
    ap.add_argument("--distractors", type=float, default=0.3,
                    help="share of answerable questions that also get a wrong-notes -> refuse example")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()

    rng = random.Random(a.seed)
    agent = AceAgent(kb_dir=a.kb, cache_path=None)
    pairs = [json.loads(l) for l in Path(a.pairs).read_text(encoding="utf-8").splitlines() if l.strip()]

    rows, n_refuse = [], 0
    for p in pairs:
        q, ans = p["q"].strip(), p["a"].strip()
        hits = agent.index.search(q, k=agent.top_k)
        notes, sources = agent._notes_block(hits) if hits else ("(none)", [])
        rows.append(example(notes, q, ans))

        # Distractor: same question, but only notes from OTHER files -> must refuse.
        if ans != REFUSAL and hits and rng.random() < a.distractors:
            used_files = {s.split("#")[0] for s in sources}
            others = [n for n in agent.index.notes if n["source"].split("#")[0] not in used_files]
            if others:
                picked = rng.sample(others, k=min(2, len(others)))
                fake_notes, _ = agent._notes_block([(0, n) for n in picked])
                rows.append(example(fake_notes, q, REFUSAL))
                n_refuse += 1

    rng.shuffle(rows)
    with open(a.out, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"wrote {len(rows)} examples ({n_refuse} distractor refusals) -> {a.out}")


if __name__ == "__main__":
    main()

"""
Measure the semantic cache's similarity cutoff on labelled question pairs.

Run: python -m evals.semantic_cache_eval

"same" pairs should share an answer; "different" pairs must not.
  hits  = same pairs that share an answer        (more is better: recall)
  wrong = different pairs that share an answer   (must be near zero)

Choose the cutoff using the tuning set. The holdout set was written before
tuning and only checks the choice; tuning on it would make it meaningless.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.config import DEFAULT_EMBEDDING_MODEL
from app.embedder import ProcessEmbedder
from app.semantic_cache import may_share_answer

CUTOFFS = (0.80, 0.85, 0.88, 0.90, 0.92, 0.94, 0.96, 0.98)


async def report(embedder: ProcessEmbedder, title: str, filename: str) -> None:
    pairs = json.loads((Path(__file__).parent / filename).read_text())

    async def score(items):
        return [
            (float(await embedder.embed(a) @ await embedder.embed(b)), may_share_answer(a, b), a, b)
            for a, b in items
        ]

    same, different = await score(pairs["same"]), await score(pairs["different"])

    print(f"\n{title}: {len(same)} same pairs, {len(different)} different pairs")
    print("          similarity only    with rules")
    print("cutoff     hits   wrong      hits   wrong")
    for cutoff in CUTOFFS:
        counts = [
            sum(s >= cutoff and (ok or not rules) for s, ok, _, _ in group)
            for rules in (False, True)
            for group in (same, different)
        ]
        print(f"{cutoff:.2f}       {counts[0]:>3}    {counts[1]:>3}       {counts[2]:>3}    {counts[3]:>3}")

    print("Closest different pairs (* = the rules miss it, only the cutoff protects):")
    for s, ok, a, b in sorted(different, reverse=True)[:6]:
        print(f"  {'*' if ok else ' '} {s:.3f}  {a}  |  {b}")


async def main() -> None:
    embedder = ProcessEmbedder(DEFAULT_EMBEDDING_MODEL)
    await embedder.start()
    await report(embedder, "TUNING", "cache_pairs.json")
    await report(embedder, "HOLDOUT", "cache_pairs_holdout.json")
    embedder.close()


if __name__ == "__main__":
    asyncio.run(main())

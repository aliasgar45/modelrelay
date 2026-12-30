# Stage 5: semantic cache

## 1. Your 30-second pitch

> I added a semantic cache, so questions that mean the same thing share one LLM
> call. A local model embeds the question and FAISS finds the closest saved one.
> The interesting part was correctness: I measured labelled question pairs and
> found that no similarity cutoff was safe. "Is Python faster than Java?" and
> "Is Java faster than Python?" scored 0.99. So I added rules for numbers,
> negation and word order, then checked the result on a separate holdout set.

## 2. How it works

```
question -> embed -> closest saved question, same client and settings?
                        | similarity >= 0.94 and rules agree
                        +-- yes -> saved answer (no tokens used)
                        +-- no  -> provider -> save the answer
```

**Code:** `app/semantic_cache.py`, `app/embedder.py`, `evals/`

## 3. Concepts

### Embeddings
A model turns text into a list of numbers (384 here). Texts used in similar ways
land close together. It measures **relatedness, not equal meaning**: opposites
appear in the same contexts, so "high" and "low" score as close.

### Cosine similarity
The angle between two vectors: 1 is the same direction, 0 is unrelated. For
vectors of length 1 it is just the dot product, which is why we normalize them.

### Vector search
`IndexFlatIP` compares against every vector: exact, and fast for small sets.
Millions of vectors need **approximate nearest neighbour** search:

| Index | Idea | Trade-off |
|---|---|---|
| Flat | Compare with everything | Exact, slows as data grows |
| IVF | Search only the nearest clusters | Can miss a match near a border |
| HNSW | Walk a graph of neighbours | Fast and accurate, uses more memory |

The same building blocks power **RAG**: embed documents, find the closest ones,
and give them to the LLM.

### Precision and recall
- **Recall:** of the pairs that should match, how many did we find?
- **Precision:** of the answers we served from cache, how many were right?

Raising the cutoff improves precision and lowers recall. Here a miss costs one
normal LLM call, but a wrong hit gives a user a wrong answer, so prefer precision.

### What we measured

| Cutoff 0.94 | Matches found | Wrong answers |
|---|---|---|
| Tuning set, similarity only | 12 of 20 | 3 of 20 |
| Tuning set, with rules | 12 of 20 | 0 of 20 |
| Holdout set, similarity only | 9 of 12 | 2 of 12 |
| Holdout set, with rules | 9 of 12 | 0 of 12 |

**Be honest about this in interviews.** These are 64 hand-written pairs, not real
traffic, and zero out of 32 does not mean zero risk. With no failures in 32 tries,
the true rate could still be up to roughly 9% (the "rule of three": 3 / n).

### Tuning set and holdout set
If you tune and grade on the same examples, you mostly measure how well you fitted
them. The holdout set was written before tuning and used only to check. This is
the same idea as train and test sets in machine learning.

### Isolation (multi-tenancy)
The client name is part of the exact-match key, so one client can never receive
another's answer. Each combination has its own index, so a search cannot even see
other clients' entries.

### Cache basics
- **TTL:** entries expire after an hour, so answers don't stay stale for long.
- **LRU eviction:** when full, remove the least recently used entry.
- **Stampede:** if 50 identical questions arrive together, all 50 miss. The fix is
  **single-flight**: one calls the provider and the rest wait. Not built yet.

### Graceful degradation
If embedding is slow (over 1 second) or broken, the request skips the cache. A
cache also *improves* availability: saved answers work while providers are down.

## 4. Bug story: the crash with no error message

The first run printed nothing and exited. PyTorch and FAISS each include their own
copy of the OpenMP threading library, and on macOS loading both crashed Python.

1. Limiting threads worked in one test, then failed 9 of 9 stress runs, because it
   depended on import order.
2. The model moved to its own process. It still crashed: a new process re-imports
   the script that started it, and that script imported FAISS.
3. FAISS is now imported only when a cache is created. 9 of 9 stress runs passed.

**Lessons:** check exit codes, don't trust a fix that worked once, and process
isolation contains failures. Killing the model process now costs a few cache
misses, not the gateway.

## 5. Weaknesses and improvements

| Weakness | Improvement |
|---|---|
| Rules miss opposites such as "high" and "low" | A second model that checks both questions mean the same |
| Rules know English negations only | Multilingual model and rules |
| "What's the weather today?" can be served stale | Don't cache time-sensitive questions |
| Each process has its own cache | Shared vector store, such as Redis |
| Requests with the same question at once all miss | Single-flight |
| Wrong hits are not detected in production | Sample hits and compare with a fresh answer |

## 6. Practice questions

<details><summary>How did you choose the similarity cutoff?</summary>

Labelled pairs, a table of hits and wrong answers per cutoff, then the choice that
gave no wrong answers with some margin. Checked on a holdout set. It must be
measured again for a different embedding model, because scores are not comparable.
</details>

<details><summary>Why compare only the last message?</summary>

One vector for a whole conversation hides small but important differences, and the
model has a length limit. Exact matching on the history is strict but safe.
</details>

<details><summary>When is a semantic cache a bad idea?</summary>

Personal, time-sensitive, creative or high-risk answers, and traffic with little
repetition. It suits FAQ and support-style questions.
</details>

<details><summary>How is this different from a provider's prompt caching?</summary>

Prompt caching reuses the processing of an identical prompt *prefix* and the model
still writes a new answer. A semantic cache skips the model completely, so it saves
more but can be wrong.
</details>

Try these yourself:
1. Your hit rate is 5%. Is the cache worth keeping? What would you calculate?
2. Why do cache hits still count towards the rate limit?
3. How would you find wrong hits in production?

## 7. Hands-on experiments

1. **Measure it:** `python -m evals.semantic_cache_eval`. Rows marked `*` are the
   ones only the cutoff protects you from.
2. **Try to fool it:** add five tricky pairs to `evals/cache_pairs.json`. If one gets
   through, can you write a rule that doesn't lose good matches?
3. **Feel the trade-off:** set `SEMANTIC_CACHE_THRESHOLD=0.80`, then ask how to
   increase and how to decrease the font size.
4. **Find your hit rate:**
   ```bash
   sqlite3 -header -column data/events.db \
     "SELECT cache, count(*) AS n, round(avg(latency_ms)) AS avg_ms
      FROM request_events GROUP BY cache"
   ```

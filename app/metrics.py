"""Read-only queries over the event log, for the dashboard."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Range name -> (length, chart bucket size), in seconds. About 50-60 buckets each.
RANGES = {
    "1h": (3600, 60),
    "24h": (86_400, 1800),
    "7d": (604_800, 10_800),
}
RECENT_LIMIT = 50


def _connect(db_path: str) -> sqlite3.Connection:
    # mode=ro: a bug here can never damage the log.
    connection = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def percentile(percent: int) -> str:
    """
    SQL for a nearest-rank percentile over rows numbered `rank` out of `n`.

    p95 is the smallest value that at least 95% of rows do not exceed. Integer
    arithmetic does the rounding up, as SQLite may lack ceil().
    """
    return f"max(CASE WHEN rank = (n * {percent} + 99) / 100 THEN value END) AS p{percent}"


def summary(db_path: str, range_name: str, now: float | None = None) -> dict[str, Any]:
    length, step = RANGES[range_name]
    now = time.time() if now is None else now
    # Align buckets to the clock so bars don't shift on every refresh.
    last_bucket = int(now) // step * step
    first_bucket = last_bucket - length + step
    since = datetime.fromtimestamp(first_bucket, timezone.utc).isoformat()
    bucket = f"CAST(strftime('%s', created_at) AS INTEGER) / {step} * {step}"

    with closing(_connect(db_path)) as db:
        # One transaction, so every number describes the same moment.
        db.execute("BEGIN")

        totals = dict(
            db.execute(
                """SELECT count(*) AS requests,
                          coalesce(sum(status_code >= 500), 0) AS failed,
                          coalesce(sum(status_code BETWEEN 400 AND 499), 0) AS rejected,
                          coalesce(sum(total_tokens), 0) AS tokens,
                          coalesce(sum(cache = 'hit'), 0) AS cache_hits,
                          coalesce(sum(cache IN ('hit', 'miss')), 0) AS cache_lookups
                   FROM request_events WHERE created_at >= ?""",
                (since,),
            ).fetchone()
        )
        # Successful requests only: rejections take about 1 ms and would make
        # latency look better exactly when things go wrong.
        totals.update(
            dict(
                db.execute(
                    f"""SELECT {percentile(50)}, {percentile(95)}, {percentile(99)} FROM (
                            SELECT latency_ms AS value, count(*) OVER () AS n,
                                   row_number() OVER (ORDER BY latency_ms) AS rank
                            FROM request_events WHERE created_at >= ? AND status_code < 400)""",
                    (since,),
                ).fetchone()
            )
        )

        series = {
            start: {"start": start, "ok": 0, "rejected": 0, "failed": 0, "p50": None, "p95": None}
            for start in range(first_bucket, last_bucket + step, step)
        }
        for row in db.execute(
            f"""SELECT {bucket} AS start, sum(status_code < 400) AS ok,
                       sum(status_code BETWEEN 400 AND 499) AS rejected,
                       sum(status_code >= 500) AS failed
                FROM request_events WHERE created_at >= ? GROUP BY start""",
            (since,),
        ):
            if row["start"] in series:
                series[row["start"]].update(dict(row))
        for row in db.execute(
            f"""SELECT start, {percentile(50)}, {percentile(95)} FROM (
                    SELECT start, value, count(*) OVER (PARTITION BY start) AS n,
                           row_number() OVER (PARTITION BY start ORDER BY value) AS rank
                    FROM (SELECT {bucket} AS start, latency_ms AS value FROM request_events
                          WHERE created_at >= ? AND status_code < 400)) GROUP BY start""",
            (since,),
        ):
            if row["start"] in series:
                series[row["start"]].update(dict(row))

        clients = db.execute(
            """SELECT coalesce(client, '(unknown key)') AS client, count(*) AS requests,
                      sum(status_code = 429) AS rate_limited,
                      coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                      coalesce(sum(completion_tokens), 0) AS completion_tokens,
                      coalesce(sum(total_tokens), 0) AS tokens
               FROM request_events WHERE created_at >= ?
               GROUP BY client ORDER BY tokens DESC, requests DESC LIMIT 20""",
            (since,),
        ).fetchall()

        # CROSS JOIN is a normal join here, but makes SQLite start from the recent
        # events instead of scanning every span ever logged.
        providers = db.execute(
            f"""SELECT provider, max(n) AS attempts, sum(failed) AS failures, {percentile(95)}
                FROM (SELECT substr(s.name, 10) AS provider, s.duration_ms AS value,
                             s.status = 'error' AS failed,
                             count(*) OVER (PARTITION BY s.name) AS n,
                             row_number() OVER (PARTITION BY s.name ORDER BY s.duration_ms) AS rank
                      FROM request_events e CROSS JOIN request_spans s USING (request_id)
                      WHERE e.created_at >= ? AND s.name LIKE 'provider:%'
                        AND s.status != 'skipped')
                GROUP BY provider ORDER BY provider""",
            (since,),
        ).fetchall()
        reasons = db.execute(
            """SELECT substr(s.name, 10) AS provider, s.detail AS reason, count(*) AS count
               FROM request_events e CROSS JOIN request_spans s USING (request_id)
               WHERE e.created_at >= ? AND s.name LIKE 'provider:%' AND s.status != 'ok'
               GROUP BY s.name, s.detail ORDER BY count DESC""",
            (since,),
        ).fetchall()

        recent = db.execute(
            """SELECT request_id, created_at, client, model, provider, status_code,
                      latency_ms, total_tokens, cache
               FROM request_events WHERE created_at >= ?
               ORDER BY created_at DESC LIMIT ?""",
            (since, RECENT_LIMIT),
        ).fetchall()

        alerts = db.execute(
            """SELECT signal, subject, opened_at, closed_at, usual, peak FROM alerts
               WHERE closed_at IS NULL OR closed_at >= ?
               ORDER BY closed_at IS NOT NULL, opened_at DESC LIMIT 20""",
            (first_bucket,),
        ).fetchall()

    return {
        "range": range_name,
        "bucket_seconds": step,
        "totals": totals,
        "series": list(series.values()),
        "clients": [dict(r) for r in clients],
        "providers": [dict(r) for r in providers],
        "reasons": [dict(r) for r in reasons],
        "recent": [dict(r) for r in recent],
        "alerts": [dict(r) for r in alerts],
    }


def trace(db_path: str, request_id: str) -> dict[str, Any] | None:
    with closing(_connect(db_path)) as db:
        event = db.execute(
            "SELECT * FROM request_events WHERE request_id = ?", (request_id,)
        ).fetchone()
        if event is None:
            return None
        spans = db.execute(
            """SELECT name, start_ms, duration_ms, status, detail FROM request_spans
               WHERE request_id = ? ORDER BY position""",
            (request_id,),
        ).fetchall()
    result = dict(event)
    result["failed_attempts"] = json.loads(result["failed_attempts"])
    result["spans"] = [dict(s) for s in spans]
    return result

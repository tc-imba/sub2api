#!/usr/bin/env python3
"""Rebuild migrated CRS usage in sub2api usage_logs with correct timing.

- Deletes prior migrated rows (request_id LIKE 'cm%').
- Recent days with surviving CRS hourly data -> rows placed at real hours.
- Older days (hourly expired) -> rows collapsed into the local-noon hour.
Per-key/account/model breakdowns and daily/overall totals are preserved exactly;
only the intra-day timestamps change.
"""
import os
import subprocess, sys, io, collections

PG_CONTAINER = "sub2api-postgres"
PG_USER = "sub2api"; PG_DB = "sub2api"
PG_PASSWORD = os.environ["PG_PASSWORD"]
CRS_REDIS = os.environ["CRS_REDIS"]
USER_ID = 1
TZ = "+08:00"

# joker keys 2fd8.../9a0c... are omitted (0 usage, deleted).
import json
KMAP = json.loads(os.environ["CRS_KEY_MAP_JSON"])


def rc(*a):
    return subprocess.run(["docker", "exec", CRS_REDIS, "redis-cli", *a], capture_output=True, text=True).stdout


def hg(k):
    o = rc("HGETALL", k).split("\n")
    return {o[i]: o[i + 1] for i in range(0, len(o) - 1, 2)}


def distribute(total, r):
    base, rem = divmod(total, r)
    return [base + (1 if i < rem else 0) for i in range(r)]


def money(micro):
    return f"{micro // 1000000}.{micro % 1000000:06d}"


def emit(buf, model_seq, km, model, date, hour, d):
    """Emit `requests` rows for one bucket at the given hour (0-23), spread within the hour."""
    R = max(int(d.get("requests", 0) or 0), 1)
    fields = {
        "input_tokens": int(d.get("inputTokens", 0) or 0),
        "output_tokens": int(d.get("outputTokens", 0) or 0),
        "cache_creation_tokens": int(d.get("cacheCreateTokens", 0) or 0),
        "cache_read_tokens": int(d.get("cacheReadTokens", 0) or 0),
        "cache_creation_5m_tokens": int(d.get("ephemeral5mTokens", 0) or 0),
        "cache_creation_1h_tokens": int(d.get("ephemeral1hTokens", 0) or 0),
    }
    dist = {f: distribute(v, R) for f, v in fields.items()}
    d_rated = distribute(int(d.get("ratedCostMicro", 0) or 0), R)
    d_real = distribute(int(d.get("realCostMicro", 0) or 0), R)
    api_key_id, account_id, kseq = km
    mseq = model_seq.setdefault(model, len(model_seq))
    n = 0
    for i in range(R):
        sec = (i * 3600) // R  # spread within the hour
        mm, ss = divmod(sec, 60)
        created = f"{date} {hour:02d}:{mm:02d}:{ss:02d}{TZ}"
        rid = f"cm{kseq}-{mseq}-{date.replace('-', '')}-{hour:02d}-{i}"
        row = [USER_ID, api_key_id, account_id, rid, model,
               dist["input_tokens"][i], dist["output_tokens"][i],
               dist["cache_creation_tokens"][i], dist["cache_read_tokens"][i],
               dist["cache_creation_5m_tokens"][i], dist["cache_creation_1h_tokens"][i],
               money(d_rated[i]), money(d_real[i]), "false", created, "1", "0"]
        buf.write(",".join(str(x) for x in row) + "\n")
        n += 1
    return n


def main():
    # 1) which (kid,model,date) have surviving hourly detail
    hourly_keys = [k for k in rc("--scan", "--pattern", "usage:*:model:hourly:*", "--count", "20000").split("\n") if k.strip()]
    hourly_covered = set()
    for k in hourly_keys:
        p = k.split(":")  # usage:<kid>:model:hourly:<model>:<date>:<hour>
        hourly_covered.add((p[1], p[4], p[5]))

    daily_keys = [k for k in rc("--scan", "--pattern", "usage:*:model:daily:*", "--count", "20000").split("\n")
                  if k.strip() and ":index:" not in k]

    cols = ["user_id", "api_key_id", "account_id", "request_id", "model",
            "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
            "cache_creation_5m_tokens", "cache_creation_1h_tokens",
            "total_cost", "actual_cost", "stream", "created_at", "rate_multiplier", "billing_type"]

    buf = io.StringIO()
    model_seq = {}
    total = 0
    hourly_rows = noon_rows = 0

    # 2) recent days: from hourly buckets (accurate timing)
    for k in hourly_keys:
        p = k.split(":")
        kid, model, date, hour = p[1], p[4], p[5], int(p[6])
        if kid not in KMAP:
            continue
        n = emit(buf, model_seq, KMAP[kid], model, date, hour, hg(k))
        total += n; hourly_rows += n

    # 3) older days: from daily buckets, collapsed to local noon (skip if hourly covered)
    for k in daily_keys:
        p = k.split(":")  # usage:<kid>:model:daily:<model>:<date>
        kid, model, date = p[1], p[4], p[5]
        if kid not in KMAP or (kid, model, date) in hourly_covered:
            continue
        n = emit(buf, model_seq, KMAP[kid], model, date, 12, hg(k))
        total += n; noon_rows += n

    print(f"Rebuilding: {total} rows  (hourly-accurate={hourly_rows}, noon-collapsed={noon_rows})")

    # 4) replace in one transaction: delete old migrated rows, COPY new
    csv = buf.getvalue()
    sql = ("BEGIN; DELETE FROM usage_logs WHERE request_id LIKE 'cm%';\n"
           f"COPY usage_logs({','.join(cols)}) FROM STDIN WITH (FORMAT csv);\n")
    payload = sql + csv + "\\.\nCOMMIT;\n"
    p = subprocess.run(
        ["docker", "exec", "-i", "-e", "PGPASSWORD=" + PG_PASSWORD, PG_CONTAINER,
         "psql", "-U", PG_USER, "-d", PG_DB, "-v", "ON_ERROR_STOP=1"],
        input=payload, capture_output=True, text=True)
    print(p.stdout.strip()); print(p.stderr.strip())
    if p.returncode != 0:
        sys.exit(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""One-shot migration of CRS per-key/model/day usage aggregates into sub2api usage_logs.

Strategy: each CRS bucket `usage:<keyId>:model:daily:<model>:<date>` is expanded into
`requests` synthetic usage_log rows so that COUNT(*) (=requests), token sums and cost sums
are all exact in aggregate. Tokens/costs are distributed integer-exact across the rows.
"""
import os
import json, subprocess, sys, urllib.request, urllib.error, io

SUB2API = os.environ["SUB2API"]
ADMIN_EMAIL = os.environ["ADMIN_EMAIL"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
CRS_REDIS = os.environ["CRS_REDIS"]
PG_CONTAINER = "sub2api-postgres"
PG_USER = "sub2api"
PG_DB = "sub2api"
PG_PASSWORD = os.environ["PG_PASSWORD"]
USER_ID = 1
FALLBACK_ACCOUNT_ID = 3  # rib (schedulable)
TZ = "+08:00"


def redis(*args):
    return subprocess.run(["docker", "exec", CRS_REDIS, "redis-cli", *args],
                          capture_output=True, text=True).stdout


def api(method, path, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(SUB2API + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print("HTTP", e.code, e.read().decode()[:300]); raise


def hgetall(key):
    out = redis("HGETALL", key).split("\n")
    return {out[i]: out[i + 1] for i in range(0, len(out) - 1, 2)}


def distribute(total, r):
    """Split integer `total` across r rows, exact. Returns list length r."""
    base, rem = divmod(total, r)
    return [base + (1 if i < rem else 0) for i in range(r)]


def main():
    token = api("POST", "/auth/login", body={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})["data"]["access_token"]

    # 1) CRS api keys -> (name)
    crs_ids = [x for x in redis("SMEMBERS", "apikey:idx:all").split("\n") if x.strip()]
    crs_keys = [(kid, hgetall("apikey:" + kid).get("name", "") or ("crs-" + kid[:8])) for kid in crs_ids]

    # 2) sub2api accounts name -> id
    accts = api("GET", "/admin/accounts?page=1&page_size=100", token)["data"]["items"]
    acct_by_name = {a["name"]: a["id"] for a in accts}

    # 3) create one sub2api key per CRS key (same name); build crsId -> (newId, name, accountId)
    kmap = {}
    for kseq, (kid, name) in enumerate(crs_keys):
        res = api("POST", "/keys", token, body={"name": name})["data"]
        acct = acct_by_name.get(name, FALLBACK_ACCOUNT_ID)
        kmap[kid] = {"new_id": res["id"], "name": name, "account_id": acct, "kseq": kseq}
        print(f"  key '{name}': crs={kid[:8]} -> sub2api id={res['id']} (account_id={acct})")

    # 4) read all per-key/model/day buckets
    buckets = [k for k in redis("--scan", "--pattern", "usage:*:model:daily:*", "--count", "5000").split("\n")
               if k.strip() and ":index:" not in k]

    cols = ["user_id", "api_key_id", "account_id", "request_id", "model",
            "input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens",
            "cache_creation_5m_tokens", "cache_creation_1h_tokens",
            "total_cost", "actual_cost", "stream", "created_at", "rate_multiplier", "billing_type"]

    buf = io.StringIO()
    total_rows = 0
    model_seq = {}
    for bkey in buckets:
        parts = bkey.split(":")
        kid, model, date = parts[1], parts[4], parts[5]
        if kid not in kmap:
            continue  # usage for a key not in idx:all (shouldn't happen)
        km = kmap[kid]
        d = hgetall(bkey)
        R = max(int(d.get("requests", 0) or 0), 1)
        fields = {
            "input_tokens": int(d.get("inputTokens", 0) or 0),
            "output_tokens": int(d.get("outputTokens", 0) or 0),
            "cache_creation_tokens": int(d.get("cacheCreateTokens", 0) or 0),
            "cache_read_tokens": int(d.get("cacheReadTokens", 0) or 0),
            "cache_creation_5m_tokens": int(d.get("ephemeral5mTokens", 0) or 0),
            "cache_creation_1h_tokens": int(d.get("ephemeral1hTokens", 0) or 0),
        }
        rated = int(d.get("ratedCostMicro", 0) or 0)
        real = int(d.get("realCostMicro", 0) or 0)
        dist = {f: distribute(v, R) for f, v in fields.items()}
        dist_rated = distribute(rated, R)
        dist_real = distribute(real, R)
        mseq = model_seq.setdefault(model, len(model_seq))
        for i in range(R):
            secs = (i * 86400) // R
            hh, rem = divmod(secs, 3600); mm, ss = divmod(rem, 60)
            created = f"{date} {hh:02d}:{mm:02d}:{ss:02d}{TZ}"
            rid = f"cm{km['kseq']}-{mseq}-{date.replace('-', '')}-{i}"
            row = [
                USER_ID, km["new_id"], km["account_id"], rid, model,
                dist["input_tokens"][i], dist["output_tokens"][i],
                dist["cache_creation_tokens"][i], dist["cache_read_tokens"][i],
                dist["cache_creation_5m_tokens"][i], dist["cache_creation_1h_tokens"][i],
                f"{dist_rated[i] // 1000000}.{dist_rated[i] % 1000000:06d}",
                f"{dist_real[i] // 1000000}.{dist_real[i] % 1000000:06d}",
                "false", created, "1", "0",
            ]
            buf.write(",".join(str(x) for x in row) + "\n")
            total_rows += 1

    print(f"\nGenerated {total_rows} usage_log rows from {len(buckets)} buckets. Loading into Postgres...")

    copy_sql = f"COPY usage_logs({','.join(cols)}) FROM STDIN WITH (FORMAT csv)"
    p = subprocess.run(
        ["docker", "exec", "-i", "-e", "PGPASSWORD=" + PG_PASSWORD, PG_CONTAINER,
         "psql", "-U", PG_USER, "-d", PG_DB, "-c", copy_sql],
        input=buf.getvalue(), capture_output=True, text=True)
    print(p.stdout.strip(), p.stderr.strip())
    if p.returncode != 0:
        sys.exit(1)


if __name__ == "__main__":
    main()

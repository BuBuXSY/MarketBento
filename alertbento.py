"""Optional MarketBento webhook outbox; does not touch trading accounts."""
import argparse
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_LINE = 16384
ALERT_TTL_MS = 600_000
# Allow a crashed sender's claim to be reclaimed well before the alert expires.
SEND_LEASE_MS = 30_000
SYMBOL = re.compile(r"[A-Z0-9]{1,24}-USDT-SWAP")
ALERT_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


def now_ms():
    return time.time_ns() // 1_000_000


def report(**fields):
    print(json.dumps(fields, separators=(",", ":")), flush=True)


def alert(row):
    if not isinstance(row, dict) or row.get("type") != "price_alert":
        return None
    if row.get("schema_version") != 1 or row.get("source") != "OKX":
        raise ValueError("unsupported alert schema")
    instrument = row.get("inst_id")
    ts, base, window = (row.get(k) for k in ("ts_ms", "baseline_ts_ms", "window_ms"))
    if (not isinstance(instrument, str) or not SYMBOL.fullmatch(instrument)
            or any(type(i) is not int for i in (ts, base, window))
            or not 0 < base < ts < 10**15 or not 0 < window <= 86_400_000 or window != ts - base
            or row.get("mode") not in ("live", "replay")):
        raise ValueError("invalid alert metadata")
    values = {}
    for field in ("last", "baseline_last", "change_pct"):
        value = row.get(field)
        if not isinstance(value, str) or len(value) > 40 or not ALERT_NUMBER.fullmatch(value):
            raise ValueError("invalid alert number")
        number = Decimal(value)
        if not number.is_finite() or number <= (-100 if field == "change_pct" else 0):
            raise ValueError("invalid alert range")
        values[field] = value
    emit = row.get("event_to_emit_ms")
    if type(emit) is not int or not -2000 <= emit <= 60_000:
        emit = None
    key = hashlib.sha256(f"OKX|{instrument}|{base}|{ts}".encode()).hexdigest()
    return dict(schema_version=1, type="price_alert", source="OKX", alert_id=key,
                inst_id=instrument, ts_ms=ts, baseline_ts_ms=base, window_ms=window,
                event_to_emit_ms=emit, mode=row["mode"], **values)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def delivery_config(allow_loopback):
    endpoint = os.environ.get("MARKETBENTO_WEBHOOK_URL", "")
    token = os.environ.get("MARKETBENTO_WEBHOOK_TOKEN", "")
    url = urlsplit(endpoint)
    local_http = (allow_loopback and url.scheme == "http"
                  and url.hostname in {"127.0.0.1", "::1"} and not token)
    if (not url.hostname or url.username is not None or url.password is not None
            or url.fragment or url.query or any(c.isspace() or ord(c) < 32 for c in endpoint)
            or (url.scheme != "https" and not local_http)
            or (token and not re.fullmatch(r"[\x21-\x7e]{1,2048}", token))):
        raise ValueError("invalid HTTPS webhook configuration")
    return endpoint, token


def post(endpoint, token, key, body):
    headers = {"Content-Type": "application/json", "Idempotency-Key": key,
               "User-Agent": "MarketBento-Alert/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(endpoint, body.encode(), headers, method="POST")
    started = time.monotonic_ns()
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=4) as response:
            status = response.status
    except HTTPError as error:
        status = error.code
        error.close()
    except (URLError, OSError, ValueError):
        status = None
    return status, (time.monotonic_ns() - started) // 1_000_000


def claim(db, key, new_alert):
    """Return the delivery data, a skip status, or None for an already completed row."""
    # Enqueue and claim atomically, but release the SQLite writer before HTTP.
    with db:
        db.execute("BEGIN IMMEDIATE")
        now = now_ms()
        if new_alert is not None:
            inserted = db.execute("INSERT OR IGNORE INTO alerts VALUES (?,?,?,'pending',?)",
                                  (key, new_alert["ts_ms"], json.dumps(new_alert), now))
            if not inserted.rowcount:
                return "duplicate"
        row = db.execute("SELECT ts, body, queued, lease_until FROM alerts LEFT JOIN senders USING (id) "
                         "WHERE id=? AND state='pending'", (key,)).fetchone()
        if row is None:
            return None
        ts, body, queued, lease_until = row
        if lease_until is not None and lease_until > now:
            return "in_flight"
        if now - ts > ALERT_TTL_MS:
            db.execute("UPDATE alerts SET state='expired' WHERE id=?", (key,))
            db.execute("DELETE FROM senders WHERE id=?", (key,))
            return "expired"
        lease_until = now + SEND_LEASE_MS
        db.execute("INSERT OR REPLACE INTO senders VALUES (?,?)", (key, lease_until))
        return ts, body, queued, lease_until


def send(db, key, endpoint, token, new_alert=None):
    item = claim(db, key, new_alert)
    if item is None:
        return True
    if isinstance(item, str):
        report(alert_id=key, status=item)
        return item != "in_flight"

    ts, body, queued, lease_until = item
    status, request_ms = post(endpoint, token, key, body)
    ack = now_ms()
    accepted = status is not None and 200 <= status < 300
    with db:
        # A late response must not release a newer sender's lease.
        released = db.execute("DELETE FROM senders WHERE id=? AND lease_until=?", (key, lease_until))
        if released.rowcount and accepted:
            db.execute("UPDATE alerts SET state='accepted' WHERE id=?", (key,))
    if not released.rowcount:
        report(alert_id=key, status="lease_lost", http_status=status, request_ms=request_ms)
        return False
    report(alert_id=key, status="receiver_accepted" if accepted else "retry_pending",
           http_status=status, request_ms=request_ms,
           queue_to_ack_ms=ack - queued if accepted and ack >= queued else None,
           event_to_ack_ms=ack - ts if accepted and ack >= ts else None,
           device_delivery_verified=False)
    return accepted


def drain(db, endpoint, token):
    while True:
        # Retry available items first. Report an unfinished drain if only active senders remain.
        pending = db.execute("SELECT id FROM alerts LEFT JOIN senders USING (id) WHERE state='pending' "
                             "ORDER BY COALESCE(lease_until > ?, 0), ts, id LIMIT 100", (now_ms(),)).fetchall()
        if not pending:
            return 0
        for (key,) in pending:
            if not send(db, key, endpoint, token):
                return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--forward", action="store_true")
    modes.add_argument("--drain", action="store_true", help="retry queued alerts; no standard input")
    parser.add_argument("--db", help="private local SQLite outbox path")
    parser.add_argument("--local-test", action="store_true", help="allow HTTP only on loopback without a token")
    args = parser.parse_args(argv)
    if not args.dry_run and (not args.db or args.db == ":memory:"):
        parser.error("a persistent --db path is required")
    db = None
    try:
        if not args.dry_run:
            endpoint, token = delivery_config(args.local_test)
            previous_mask = os.umask(0o077)
            try:
                db = sqlite3.connect(args.db, timeout=12)
                db.execute("CREATE TABLE IF NOT EXISTS alerts (id TEXT PRIMARY KEY, ts INTEGER, "
                           "body TEXT, state TEXT, queued INTEGER)")
                db.execute("CREATE TABLE IF NOT EXISTS senders (id TEXT PRIMARY KEY, lease_until INTEGER NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS sink (id INTEGER PRIMARY KEY, digest TEXT)")
                digest = hashlib.sha256(endpoint.encode()).hexdigest()
                db.execute("INSERT OR IGNORE INTO sink VALUES (1, ?)", (digest,))
                if db.execute("SELECT digest FROM sink WHERE id=1").fetchone()[0] != digest:
                    raise ValueError("use a different outbox for a different receiver")
                db.execute("DELETE FROM alerts WHERE ts < ?", (now_ms() - 7 * 86_400_000,))
                db.execute("DELETE FROM senders WHERE lease_until <= ?", (now_ms(),))
                db.commit()
            finally:
                os.umask(previous_mask)
        if args.drain:
            return drain(db, endpoint, token)
        failed = False
        while line := sys.stdin.buffer.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                raise ValueError("alert record too large")
            row = alert(json.loads(line))
            if row is None:
                continue
            key, ts = row["alert_id"], row["ts_ms"]
            if args.dry_run:
                report(alert_id=key, status="dry_run", payload=row)
                continue
            if row["mode"] != "live" or not -2000 <= now_ms() - ts <= ALERT_TTL_MS:
                report(alert_id=key, status="ignored_replay_or_stale")
                continue
            if not send(db, key, endpoint, token, new_alert=row):
                failed = True
        return 1 if failed else 0
    except (ValueError, InvalidOperation, sqlite3.Error, OSError):
        print("Alert relay stopped: invalid input, receiver configuration, or outbox.", file=sys.stderr)
        return 2
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    sys.exit(main())

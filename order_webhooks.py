"""Order notification queue. Callers own transaction boundaries."""
import re

def parse_notification(payload, application_id):
    if not isinstance(payload, dict) or payload.get("topic") != "orders_v2":
        return None
    if not application_id or str(payload.get("application_id")) != str(application_id):
        return None
    resource = payload.get("resource")
    user = str(payload.get("user_id", ""))
    if not isinstance(resource, str) or not re.fullmatch(r"[0-9]{1,24}", user):
        return None
    match = re.fullmatch(r"/orders/([0-9]{1,24})", resource)
    return (user, match.group(1)) if match else None

def init_order_queue(conn, execute):
    execute(conn, """CREATE TABLE IF NOT EXISTS order_notification_queue (
        conexao_id INTEGER NOT NULL, order_id TEXT NOT NULL,
        generation BIGINT NOT NULL DEFAULT 1,
        attempts INTEGER NOT NULL DEFAULT 0,
        available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        lease_until TIMESTAMPTZ, dead BOOLEAN NOT NULL DEFAULT false,
        PRIMARY KEY (conexao_id, order_id))""")
    execute(conn, """CREATE INDEX IF NOT EXISTS idx_order_notification_ready
        ON order_notification_queue (available_at) WHERE NOT dead""")

def enqueue(conn, execute, cid, oid):
    execute(conn, """INSERT INTO order_notification_queue (conexao_id, order_id)
        VALUES (%s,%s) ON CONFLICT (conexao_id, order_id) DO UPDATE SET
        generation=order_notification_queue.generation+1,
        attempts=0, dead=false, available_at=now()""", (cid, oid))

def claim(conn, query, excluded_stores=()):
    exclusion = "AND NOT (conexao_id = ANY(%s::integer[]))" if excluded_stores else ""
    sql = """WITH candidate AS (
        SELECT conexao_id, order_id FROM order_notification_queue
        WHERE NOT dead AND available_at<=now()
          AND (lease_until IS NULL OR lease_until<=now())
          {exclusion}
        ORDER BY available_at, conexao_id, order_id
        LIMIT 1 FOR UPDATE SKIP LOCKED)
        UPDATE order_notification_queue q SET
          lease_until=now()+interval '5 minutes', attempts=q.attempts+1,
          generation=q.generation+1
        FROM candidate c WHERE q.conexao_id=c.conexao_id AND q.order_id=c.order_id
        RETURNING q.conexao_id,q.order_id,q.generation,q.attempts,q.lease_until""".format(exclusion=exclusion)
    rows = query(conn, sql, (list(excluded_stores),)) if excluded_stores else query(conn, sql)
    return rows[0] if rows else None

def finish(conn, execute, job, success):
    key = (job["conexao_id"], job["order_id"], job["generation"])
    if success:
        result = execute(conn, """DELETE FROM order_notification_queue
            WHERE conexao_id=%s AND order_id=%s AND generation=%s""", key)
    else:
        delay = min(3600, 15 * 2 ** min(job["attempts"], 8))
        result = execute(conn, """UPDATE order_notification_queue SET lease_until=NULL,
            dead=(attempts>=12), available_at=now()+%s*interval '1 second'
            WHERE conexao_id=%s AND order_id=%s AND generation=%s""",
            (delay, *key))

    if result.rowcount == 0:
        _release_superseded_lease(conn, execute, job, key)


def defer_busy_store(conn, execute, job):
    """A collector owns this store; no order fetch was attempted."""
    key = (job["conexao_id"], job["order_id"], job["generation"])
    result = execute(conn, """UPDATE order_notification_queue SET lease_until=NULL,
        attempts=GREATEST(attempts-1, 0), available_at=now()+interval '15 seconds'
        WHERE conexao_id=%s AND order_id=%s AND generation=%s""", key)
    if result.rowcount == 0:
        _release_superseded_lease(conn, execute, job, key)


def _release_superseded_lease(conn, execute, job, key):
    # A fresh notification can advance the generation without taking the
    # lease. Release only our own lease, never one from a later claimant.
    execute(conn, """UPDATE order_notification_queue SET lease_until=NULL
        WHERE conexao_id=%s AND order_id=%s AND generation>%s
          AND lease_until=%s""", (*key, job["lease_until"]))

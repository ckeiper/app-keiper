"""Isolated PostgreSQL regression for order_webhook worker scheduling.

Run with ORDER_WEBHOOK_TEST_DSN pointing at a disposable loopback database.
All objects live in a newly created random schema; no network API is used.
"""
import ast
from contextlib import closing, contextmanager
import logging
import os
from pathlib import Path
import time
import types
import unittest
import uuid

import order_webhooks as queue
from sync_exclusion import store_sync_lock


@unittest.skipUnless(os.environ.get("ORDER_WEBHOOK_TEST_DSN"), "requires disposable PostgreSQL")
class WorkerPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg2
        from psycopg2.extras import RealDictCursor
        from psycopg2.extensions import parse_dsn
        dsn = os.environ["ORDER_WEBHOOK_TEST_DSN"]
        assert parse_dsn(dsn).get("host") in ("localhost", "127.0.0.1", "::1")
        self.schema = "webhook_test_" + uuid.uuid4().hex
        self.connect_admin = lambda: psycopg2.connect(dsn)
        with closing(self.connect_admin()) as conn, conn:
            with conn.cursor() as cur:
                cur.execute("CREATE SCHEMA " + self.schema)
        self.addCleanup(self.drop_schema)

        def connect():
            return psycopg2.connect(dsn, options="-c search_path=" + self.schema)

        def query(conn, sql, params=None):
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchall()

        def execute(conn, sql, params=None):
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return types.SimpleNamespace(rowcount=cur.rowcount)

        self.connect, self.query, self.execute = connect, query, execute
        with closing(connect()) as conn, conn:
            queue.init_order_queue(conn, execute)
            execute(conn, "CREATE TABLE conexoes(id int, status text, cliente text, user_id bigint)")
            execute(conn, "INSERT INTO conexoes VALUES (1,'ativa','A',11),(2,'ativa','B',22)")
        self.fetched = []
        self.fail_orders = set()
        self.claims = 0

        def claim(conn, query, excluded_stores=()):
            self.claims += 1
            return queue.claim(conn, query, excluded_stores)

        def sync(cid, token, uid, oid, *_):
            self.fetched.append((cid, oid))
            return oid not in self.fail_orders

        main = ast.parse(Path(__file__).with_name("main.py").read_text())
        node = next(n for n in main.body if isinstance(n, ast.FunctionDef)
                    and n.name == "job_order_notifications")
        env = dict(closing=closing, banco=connect, consultar=query, executar=execute,
                   time=time, order_webhooks=types.SimpleNamespace(
                       claim=claim, finish=queue.finish, defer_busy_store=queue.defer_busy_store),
                   store_sync_lock=store_sync_lock, order_webhooks_enabled=lambda: True,
                   token_atual=lambda _: "synthetic", sync_single_order=sync,
                   api_get=lambda *_: self.fail("network API must not be called"),
                   app=types.SimpleNamespace(logger=logging.getLogger(__name__)))
        exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py", "exec"), env)
        self.run_worker = env["job_order_notifications"]

    def drop_schema(self):
        with closing(self.connect_admin()) as conn, conn:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA " + self.schema + " CASCADE")

    def seed(self, cid, oid, attempts=0):
        with closing(self.connect()) as conn, conn:
            queue.enqueue(conn, self.execute, cid, oid)
            self.execute(conn, "UPDATE order_notification_queue SET attempts=%s "
                               "WHERE conexao_id=%s AND order_id=%s", (attempts, cid, oid))

    def rows(self):
        with closing(self.connect()) as conn, conn:
            return self.query(conn, "SELECT * FROM order_notification_queue ORDER BY conexao_id, order_id")

    @contextmanager
    def collector(self, *cids):
        with closing(self.connect()) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                for cid in cids:
                    cur.execute("SELECT pg_try_advisory_lock(72592, %s)", (cid,))
                    self.assertTrue(cur.fetchone()[0])
            yield

    def test_busy_store_does_not_block_free_store_or_spend_retries(self):
        for i in range(60):
            self.seed(1, str(100+i), attempts=11)
        self.seed(2, "200")
        with self.collector(1):
            self.run_worker()
        self.assertEqual(self.fetched, [(2, "200")])
        rows = self.rows()
        self.assertEqual(len(rows), 60)
        self.assertTrue(all(r["attempts"] == 11 and not r["dead"] and
                            r["lease_until"] is None for r in rows))
        self.assertLessEqual(self.claims, 3)
        # Advance readiness for the isolated test, representing the delay elapsing.
        with closing(self.connect()) as conn, conn:
            self.execute(conn, "UPDATE order_notification_queue SET available_at=now()")
        self.run_worker()
        self.run_worker()
        self.assertEqual(len(self.rows()), 0)
        self.assertEqual(len(self.fetched), 61)

    def test_all_stores_busy_terminates(self):
        for cid in (1, 2):
            for i in range(40):
                self.seed(cid, str(i))
        with self.collector(1, 2):
            self.run_worker()
        self.assertEqual(self.fetched, [])
        self.assertEqual(len(self.rows()), 80)
        self.assertTrue(all(r["attempts"] == 0 and not r["dead"] for r in self.rows()))
        self.assertEqual(self.claims, 3)

    def test_actual_failed_fetch_still_backs_off(self):
        self.seed(1, "300")
        self.fail_orders.add("300")
        self.run_worker()
        with closing(self.connect()) as conn, conn:
            row = self.query(conn, "SELECT attempts, dead, lease_until, "
                                   "EXTRACT(epoch FROM available_at-now()) AS delay "
                                   "FROM order_notification_queue")[0]
        self.assertEqual(self.fetched, [(1, "300")])
        self.assertEqual(row["attempts"], 1)
        self.assertFalse(row["dead"])
        self.assertIsNone(row["lease_until"])
        self.assertGreater(row["delay"], 20)
        self.assertLessEqual(row["delay"], 30)

    def test_fresh_notification_during_deferral_and_lease_safety(self):
        self.seed(1, "400", attempts=11)
        with closing(self.connect()) as conn, conn:
            old = queue.claim(conn, self.query)
        with closing(self.connect()) as conn, conn:
            queue.enqueue(conn, self.execute, 1, "400")
        with closing(self.connect()) as conn, conn:
            queue.defer_busy_store(conn, self.execute, old)
            new = queue.claim(conn, self.query)
        self.assertIsNotNone(new)
        self.assertEqual(new["attempts"], 1)
        with closing(self.connect()) as conn, conn:
            queue.defer_busy_store(conn, self.execute, old)
        self.assertEqual(self.rows()[0]["lease_until"], new["lease_until"])
        self.assertEqual(self.rows()[0]["attempts"], 1)
        with closing(self.connect()) as conn, conn:
            queue.finish(conn, self.execute, new, True)
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()

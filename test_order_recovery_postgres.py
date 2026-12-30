"""Order polling catch-up with a disposable PostgreSQL DB and synthetic ML API.

The fake search models hour-precision inclusive upper bounds and descending
pagination; it is not a load benchmark or a connection to Mercado Livre.
"""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import os
import unittest
from unittest.mock import patch
import uuid

from sales_metrics import summarize
from sales_sync import collect_day, sync_orders, sync_single_order

TZ = timezone(timedelta(hours=-3))
DAY = date(2026, 12, 30)
SELLER = 11


def order(oid, stamp):
    return {
        "id": oid, "seller": {"id": SELLER}, "date_created": stamp.isoformat(),
        "date_closed": stamp.isoformat(), "status": "paid", "currency_id": "BRL",
        "total_amount": 20, "payments": [{"id": oid, "status": "approved"}],
        "order_items": [{"item": {"id": "MLBTEST"}, "quantity": 1, "unit_price": 20}],
    }


def at(day, hour, minute=0, second=0):
    return datetime.combine(day, datetime.min.time(), TZ) + timedelta(
        hours=hour, minutes=minute, seconds=second)


class SearchFixture:
    def __init__(self, orders=()):
        self.orders = {str(row["id"]): row for row in orders}
        self.calls = []

    def get(self, token, path, params=None):
        assert token == "synthetic"
        if path.startswith("/orders/") and path != "/orders/search":
            return self.orders[path.rsplit("/", 1)[1]], None
        assert path == "/orders/search" and params["seller"] == SELLER
        start = datetime.fromisoformat(params["order.date_created.from"])
        end = datetime.fromisoformat(params["order.date_created.to"])
        assert start.minute == end.minute == start.second == end.second == 0
        self.calls.append((start, end, params["offset"]))
        matches = [row for row in self.orders.values()
                   if start <= datetime.fromisoformat(row["date_created"]) < end + timedelta(hours=1)]
        matches.sort(key=lambda r: (r["date_created"], r["id"]), reverse=True)
        offset = params["offset"]
        return {"results": matches[offset:offset+params["limit"]],
                "paging": {"total": len(matches)}}, None


@unittest.skipUnless(os.environ.get("ORDER_WEBHOOK_TEST_DSN"), "requires disposable PostgreSQL")
class OrderCatchupPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg2
        from psycopg2.extensions import parse_dsn
        from psycopg2.extras import RealDictCursor
        self.dsn = os.environ["ORDER_WEBHOOK_TEST_DSN"]
        if parse_dsn(self.dsn).get("host") not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Disposable loopback PostgreSQL only")
        self.schema = "order_catchup_" + uuid.uuid4().hex

        def admin():
            return psycopg2.connect(self.dsn)

        def connect():
            return psycopg2.connect(self.dsn, options="-c search_path=" + self.schema)

        def query(conn, sql, params=None):
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchall()

        def execute(conn, sql, params=None):
            with conn.cursor() as cur:
                cur.execute(sql, params)

        self.connect, self.query, self.execute = connect, query, execute

        def cleanup():
            with closing(admin()) as conn, conn:
                execute(conn, "DROP SCHEMA " + self.schema + " CASCADE")

        with closing(admin()) as conn, conn:
            execute(conn, "CREATE SCHEMA " + self.schema)
        self.addCleanup(cleanup)
        with self.banco() as conn:
            execute(conn, """CREATE TABLE pedidos(
                conexao_id int, pedido_id text, status text, total numeric, moeda text,
                fechado_em text, atualizado_em bigint, criado_em text,
                pagamentos_json jsonb, unidades int, vendas_verificado_em bigint,
                vendas_dia_coleta text, PRIMARY KEY (conexao_id,pedido_id))""")
            execute(conn, """CREATE TABLE pedidos_itens(
                conexao_id int, pedido_id text,item_id text,quantidade int,
                preco_unitario numeric,atualizado_em bigint,
                PRIMARY KEY(conexao_id,pedido_id,item_id))""")
            execute(conn, """CREATE TABLE vendas_cobertura(
                conexao_id int, dia text, atualizado_em bigint, PRIMARY KEY(conexao_id,dia))""")
        self.errors = []

    @contextmanager
    def banco(self):
        with closing(self.connect()) as conn, conn:
            yield conn

    def log(self, cid, kind, text):
        self.errors.append((cid, kind, text))

    def sync(self, when, fixture, today_only):
        with patch("sales_sync.reporting_today", return_value=when.date()), \
             patch("sales_sync.time.time", return_value=when.timestamp()):
            return sync_orders(1, "synthetic", SELLER, self.banco, self.query,
                               self.execute, fixture.get, self.log, today_only=today_only)

    def state(self):
        with self.banco() as conn:
            rows = self.query(conn, "SELECT * FROM pedidos ORDER BY pedido_id")
            items = self.query(conn, "SELECT * FROM pedidos_itens ORDER BY pedido_id")
            coverage = self.query(conn, "SELECT dia FROM vendas_cobertura")
        return rows, items, {row["dia"] for row in coverage}

    def test_missed_notification_across_midnight_requires_normal_sync(self):
        next_day = DAY + timedelta(days=1)
        api = SearchFixture([order(1, at(DAY, 23, 40))])
        self.assertTrue(self.sync(at(DAY, 23, 45), api, True))
        api.orders["2"] = order(2, at(DAY, 23, 57))
        api.orders["3"] = order(3, at(next_day, 0, 1))
        self.assertTrue(self.sync(at(next_day, 0, 15), api, True))
        rows, items, covered = self.state()
        self.assertEqual({r["pedido_id"] for r in rows}, {"1", "3"})
        self.assertIn(DAY.isoformat(), covered)
        # Yesterday's prior coverage is present but wasn't a final end-of-day read.
        before = len(api.calls)
        self.assertTrue(self.sync(at(next_day, 0, 20), api, False))
        self.assertTrue(any(call[0].date() == DAY for call in api.calls[before:]))
        rows, items, covered = self.state()
        self.assertEqual({r["pedido_id"] for r in rows}, {"1", "2", "3"})
        self.assertEqual(len(rows), len(items))
        self.assertTrue({DAY.isoformat(), next_day.isoformat()} <= covered)
        # Replay the recovered order through both the webhook and polling paths.
        self.assertTrue(sync_single_order(1, "synthetic", SELLER, "2", self.connect,
                                         self.query, self.execute, api.get))
        self.assertTrue(self.sync(at(next_day, 0, 25), api, False))
        rows, items, covered = self.state()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(items), 3)
        self.assertEqual(summarize(rows, DAY, DAY, covered)["orders"], 2)
        self.assertEqual(self.errors, [])

    def test_dense_hour_invalidates_coverage_and_keeps_partial_orders_idempotently(self):
        api = SearchFixture([order(1, at(DAY, 10))])
        self.assertTrue(self.sync(at(DAY, 10, 1), api, True))
        api.orders.update({str(i): order(i, at(DAY, 10, 25)) for i in range(2, 1101)})
        for _ in range(2):
            api.calls.clear()
            self.errors.clear()
            self.assertFalse(self.sync(at(DAY, 11), api, True))
            rows, items, covered = self.state()
            self.assertEqual(len(rows), 1001)  # 1000 newest + one seen earlier
            self.assertEqual(len(items), len(rows))
            self.assertTrue({r["pedido_id"] for r in rows} <= set(api.orders))
            self.assertNotIn(DAY.isoformat(), covered)
            self.assertEqual(len(self.errors), 1)
            self.assertIn("1000 resultados", self.errors[0][2])
            self.assertLessEqual(len(api.calls), 320)
            self.assertIsNone(summarize(rows, DAY, DAY, covered)["orders"])

    def test_adjacent_hours_can_hit_cap_with_inclusive_search_boundary(self):
        orders = [order(i, at(DAY, 10)) for i in range(1, 601)]
        orders += [order(i, at(DAY, 11)) for i in range(601, 1201)]
        api = SearchFixture(orders)
        rows, complete, reason = collect_day("synthetic", SELLER, api.get, DAY)
        self.assertFalse(complete)
        self.assertEqual(len(rows), 1000)
        self.assertIn("1000 resultados", reason)
        self.assertLessEqual(len(api.calls), 320)


if __name__ == "__main__":
    unittest.main()

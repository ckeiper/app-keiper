import unittest
from types import SimpleNamespace
from order_webhooks import parse_notification, enqueue, claim, finish, defer_busy_store

class OrderWebhookTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_notification(dict(topic="orders_v2", application_id=12,
            user_id=34, resource="/orders/56"), "12"), ("34", "56"))

    def test_invalid(self):
        base = dict(topic="orders_v2", application_id=12, user_id=34, resource="/orders/56")
        for patch in (dict(topic="items"), dict(application_id=13),
                      dict(user_id="-1"), dict(resource="/orders/56?x=1"),
                      dict(resource="https://example.com/orders/56")):
            self.assertIsNone(parse_notification(dict(base, **patch), "12"))
        self.assertIsNone(parse_notification(base, None))
        self.assertIsNone(parse_notification([], "12"))

    def test_queue_generation(self):
        calls = []
        def execute(conn, sql, params):
            calls.append((sql, params))
            return SimpleNamespace(rowcount=1)
        enqueue(None, execute, 1, "2")
        self.assertIn("generation+1", calls[-1][0])
        job = dict(conexao_id=1, order_id="2", generation=3, attempts=1)
        finish(None, execute, job, True)
        self.assertIn("generation=%s", calls[-1][0])
        self.assertEqual(calls[-1][1], (1, "2", 3))
        finish(None, execute, job, False)
        self.assertEqual(calls[-1][1], (30, 1, "2", 3))
        self.assertIn("attempts>=12", calls[-1][0])

    def test_stale_finish_releases_only_its_own_lease(self):
        for success in (True, False):
            with self.subTest(success=success):
                calls = []
                def execute(conn, sql, params):
                    calls.append((sql, params))
                    return SimpleNamespace(rowcount=0)
                job = dict(conexao_id=1, order_id="2", generation=3, attempts=1,
                           lease_until="original lease")
                finish(None, execute, job, success)
                self.assertEqual(len(calls), 2)
                sql, params = calls[-1]
                self.assertIn("SET lease_until=NULL", sql)
                self.assertIn("generation>%s", sql)
                self.assertIn("lease_until=%s", sql)
                self.assertEqual(params, (1, "2", 3, "original lease"))

    def test_claim(self):
        def query(conn, sql):
            self.assertIn("SKIP LOCKED", sql)
            self.assertIn("generation=q.generation+1", sql)
            self.assertIn("q.lease_until", sql.split("RETURNING", 1)[1])
            return []
        self.assertIsNone(claim(None, query))

    def test_claim_excludes_busy_stores(self):
        def query(conn, sql, params):
            self.assertIn("NOT (conexao_id = ANY", sql)
            self.assertEqual(set(params[0]), {1, 2})
            return []
        self.assertIsNone(claim(None, query, {1, 2}))

    def test_busy_deferral_does_not_consume_retry(self):
        calls = []
        def execute(conn, sql, params):
            calls.append((sql, params))
            return SimpleNamespace(rowcount=0)
        job = dict(conexao_id=1, order_id="2", generation=3, attempts=12,
                   lease_until="original lease")
        defer_busy_store(None, execute, job)
        self.assertIn("attempts=GREATEST(attempts-1, 0)", calls[0][0])
        self.assertIn("generation=%s", calls[0][0])
        self.assertEqual(calls[0][1], (1, "2", 3))
        self.assertIn("lease_until=%s", calls[1][0])
        self.assertEqual(calls[1][1], (1, "2", 3, "original lease"))

if __name__ == "__main__":
    unittest.main()

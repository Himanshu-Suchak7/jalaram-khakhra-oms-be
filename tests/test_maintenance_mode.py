"""MAINTENANCE_MODE write freeze: nothing but GET / reaches a route; the browser can read the 503."""
import os
import unittest
from unittest import mock

os.environ.setdefault("DATABASE_URL", "postgresql://synthetic:synthetic@localhost:5432/oms-dev")

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from database.database import get_db  # noqa: E402

ORIGIN = "https://jalaram-khakhra-oms-fe.vercel.app"


class MaintenanceModeTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)

    def frozen(self):
        return mock.patch.object(main.settings, "MAINTENANCE_MODE", True)

    def test_off_by_default(self):
        self.assertFalse(main.settings.MAINTENANCE_MODE)

    def test_blocks_writes_reads_and_login_before_any_route_or_db(self):
        calls = [("post", "/auth/login"), ("post", "/orders"), ("patch", "/orders/x/status"),
                 ("put", "/business/x"), ("delete", "/products/x"), ("post", "/whatsapp/send-bill/x"),
                 ("get", "/orders/x/invoice.pdf"), ("get", "/orders/x/invoice"), ("get", "/catalogue/pdf"),
                 ("get", "/products"), ("post", "/products/upload-image")]
        def no_db():
            raise AssertionError("database touched")
        main.app.dependency_overrides[get_db] = no_db
        self.addCleanup(main.app.dependency_overrides.clear)
        with self.frozen():
            for method, path in calls:
                with self.subTest(f"{method} {path}"):
                    r = getattr(self.client, method)(path, headers={"Origin": ORIGIN})
                    self.assertEqual(r.status_code, 503)
                    self.assertEqual(r.json()["detail"], main.MAINTENANCE_MESSAGE)
                    self.assertEqual(r.headers.get("access-control-allow-origin"), ORIGIN)  # readable by the app
                    self.assertEqual(r.headers.get("retry-after"), "300")

    def test_health_and_cors_preflight_still_answer(self):
        with self.frozen():
            self.assertEqual(self.client.get("/").status_code, 200)
            r = self.client.options("/orders", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
            self.assertEqual(r.status_code, 200)

    def test_normal_when_off(self):
        r = self.client.post("/auth/login", data={})
        self.assertNotEqual(r.status_code, 503)


if __name__ == "__main__":
    unittest.main()

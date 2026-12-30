import asyncio
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from llmpivot import PromptManager
from llmpivot.auth import hash_password
from llmpivot.spend import SpendLedger


class SpendTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = SpendLedger(str(self.root / "usage.db"), {"test": ("0.10", "0.225"), "free": ("0", "0")})
        self.source = str(self.root / "studio.db")
        self.manager = PromptManager(db_path=self.source, spend=self.ledger, tenant_id="alpha",
                                     auth_mode="rbac", cookie_secure=False, bootstrap_admin=False,
                                     secret_key=secrets.token_hex(32), fallback_snapshot=False)
        self.storage = self.manager.storage
        asyncio.run(self.storage.create_version("report", "private prompt", "owner", None, True, "alpha"))
        version = asyncio.run(self.manager.get_with_meta("report"))["version_id"]
        self.call = dict(event_id="r1", version_id=version, model="test", input_tokens=10, output_tokens=2)

    def record(self, **changes):
        return asyncio.run(self.manager.record_usage(**{**self.call, **changes}))

    def test_pricing_is_independent_of_the_callers_decimal_precision(self):
        from decimal import localcontext

        with localcontext() as context:
            context.prec = 4
            self.manager.spend = SpendLedger(self.ledger.path, {"test": ("123.456", "31.415")})
            with self.assertRaises(ValueError):
                SpendLedger(self.ledger.path, {"test": ("123.4567", "0")})
            self.assertEqual(context.prec, 4)
        self.record()
        rows = asyncio.run(self.ledger.summary("alpha"))
        self.assertEqual(rows[0]["priced_nusd"], 10 * 123456 + 2 * 31415)

    def test_price_coverage_retry_and_tenant_boundary(self):
        self.assertTrue(self.record())
        self.assertFalse(self.record())
        with self.assertRaises(ValueError):
            self.record(output_tokens=4)
        with self.assertRaises(ValueError):
            self.record(input_tokens=-1)
        asyncio.run(self.storage.create_version("report", "other", "owner", None, True, "beta"))
        other = asyncio.run(self.storage.fetch_active_version("report", "beta"))["id"]
        with self.assertRaises(ValueError):
            self.record(version_id=other)
        self.record(event_id="r2", model="unknown")
        self.record(event_id="r3", model="free")
        rows = {r["model"]: r for r in asyncio.run(self.ledger.summary("alpha"))}
        self.assertEqual(rows["test"]["priced_nusd"], 1450)
        self.assertEqual(rows["test"]["requests"], 1)
        self.assertEqual(rows["free"]["priced_nusd"], 0)
        self.assertEqual(rows["unknown"]["unpriced_requests"], 1)
        self.assertIsNone(rows["unknown"]["priced_nusd"])
        self.assertEqual(asyncio.run(self.ledger.summary("beta")), [])
        self.assertNotIn(b"private prompt", Path(self.ledger.path).read_bytes())

    def test_live_admin_check(self):
        self.record()
        asyncio.run(self.storage.create_user("owner", hash_password("local-test"), role="admin", tenant_id="alpha"))
        with TestClient(self.manager.mount_ui(), follow_redirects=False) as client:
            self.assertEqual(client.get("/spend").status_code, 403)
            login = client.post("/login", data={"username": "owner", "password": "local-test"})
            self.assertEqual(login.status_code, 303)
            self.assertEqual(client.get("/spend?tenant=beta").status_code, 400)
            self.assertEqual(client.get("/spend?format=json").json()[0]["inputs"], 10)
            with closing(sqlite3.connect(self.source)) as db:
                db.execute("UPDATE users SET role='viewer' WHERE username='owner'")
                db.commit()
            self.assertEqual(client.get("/spend").status_code, 403)

    def test_only_a_current_admin_can_issue_a_scoped_viewer(self):
        from unittest.mock import patch
        import httpx

        origin = "http://127.0.0.1:4170"
        self.manager.spend = SpendLedger(self.ledger.path, {}, origin=origin,
                                         dashboard="usage", issuer="test-issuer")
        asyncio.run(self.storage.create_user("owner", hash_password("local-test"), role="admin", tenant_id="alpha"))
        endpoint = origin + "/api/dashboards/usage/embed"
        viewer = origin + "/embed/usage#token=viewer"
        with patch("httpx.AsyncClient.post") as issue, TestClient(self.manager.mount_ui()) as client:
            issue.return_value = httpx.Response(200, request=httpx.Request("POST", endpoint), json={"url": viewer})
            self.assertEqual(client.get("/spend").status_code, 403)
            client.post("/login", data={"username": "owner", "password": "local-test"}, follow_redirects=False)
            self.assertEqual(client.get("/spend?tenant=beta").status_code, 400)
            issue.assert_not_called()
            page = client.get("/spend")
            self.assertEqual(page.status_code, 200)
            self.assertIn(viewer, page.text)
            self.assertNotIn("test-issuer", page.text)
            issue.assert_awaited_once_with(
                endpoint, headers={"Authorization": "Bearer test-issuer"},
                json={"expiresIn": 60, "allowedOrigins": [origin], "permissions": {},
                      "rowFilters": [{"field": "tenant", "op": "eq", "value": "alpha"}]},
            )
            with closing(sqlite3.connect(self.source)) as db:
                db.execute("UPDATE users SET role='viewer' WHERE username='owner'")
                db.commit()
            self.assertEqual(client.get("/spend").status_code, 403)
            self.assertEqual(client.get("/spend?format=json").status_code, 403)
            issue.assert_awaited_once()

    def test_signed_session_cannot_select_a_different_tenant(self):
        # Match the user ID, login name, role and signing key across two isolated app databases.
        beta = PromptManager(db_path=str(self.root / "beta.db"), spend=self.ledger, tenant_id="beta",
                             auth_mode="rbac", cookie_secure=False, bootstrap_admin=False,
                             secret_key=self.manager.secret_key, fallback_snapshot=False)
        for manager in (self.manager, beta):
            asyncio.run(manager.storage.create_user("owner", hash_password("local-test"), role="admin",
                                                    tenant_id=manager.tenant_id))
        with TestClient(self.manager.mount_ui()) as alpha_client, TestClient(beta.mount_ui()) as beta_client:
            alpha_client.post("/login", data={"username": "owner", "password": "local-test"})
            self.assertEqual(alpha_client.get("/spend").status_code, 200)
            beta_client.cookies.update(alpha_client.cookies)
            self.assertEqual(beta_client.get("/spend").status_code, 403)

    def test_unsupported_storage_and_roles_fail_closed(self):
        with self.assertRaises(ValueError):
            PromptManager(db_path=self.source, spend=self.ledger, auth_mode="disabled")
        with self.assertRaises(ValueError):
            PromptManager(db_path=self.source, spend=self.ledger, storage_type="mongodb",
                          auth_mode="rbac", secret_key=secrets.token_hex(32))

    def test_provisioning_checks_ledger_before_contacting_service(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from unittest.mock import patch
        from llmpivot.provision_spend import main

        destination = self.root / "viewer.env"
        with patch.dict("os.environ", REPORT_ORIGIN="http://127.0.0.1:4170", ADMIN_TOKEN="test-only"), \
                patch("llmpivot.provision_spend.httpx.Client") as client, redirect_stderr(StringIO()):
            with patch("sys.argv", ["setup", self.source, str(destination)]), self.assertRaises(SystemExit):
                main()
            self.assertFalse(destination.exists())
            destination.write_text("preserve me")
            with patch("sys.argv", ["setup", self.ledger.path, str(destination)]), self.assertRaises(SystemExit):
                main()
            self.assertEqual(destination.read_text(), "preserve me")
            client.assert_not_called()

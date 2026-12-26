from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from review_agent.console.app import create_app
from review_agent.console.auth import bootstrap_admin
from review_agent.postgres.runtime import PostgreSQLRuntime
from review_agent.settings import PostgresDatabaseUrl
from tests import support

DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")
ORIGIN = "https://admin.example.test"
PASSWORD = "local-test-password-only"


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class AdminAPITestCase(unittest.TestCase):
    def setUp(self) -> None:
        support.reset_postgres_schema(DSN)
        asyncio.run(
            bootstrap_admin(PostgresDatabaseUrl(DSN), "admin@example.com", PASSWORD)
        )
        static = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (static / "index.html").write_text("<html>Admin</html>")
        (static / "api-docs.html").write_text("<html>API reference</html>")
        app = create_app(
            PostgreSQLRuntime(PostgresDatabaseUrl(DSN)),
            public_url=ORIGIN,
            static_dir=static,
        )
        client = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        # Exit the ASGI lifespan before closing the underlying HTTP client.
        self.addCleanup(client.close)
        self.client = self.enterContext(client)

    def login(self, email: str = "admin@example.com", password: str = PASSWORD) -> None:
        self.assertEqual(
            self.client.post(
                "/api/auth/login", data={"username": email, "password": password}
            ).status_code,
            204,
        )

    def authorize_audit(self, team_id: int | None = None) -> None:
        response = self.client.post(
            "/api/audit/access",
            params={"team_id": team_id} if team_id is not None else {},
            json={
                "purpose": "access_review",
                "reason": "Verify administration change attribution",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.client.headers["X-Audit-Access-ID"] = response.json()["id"]

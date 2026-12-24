from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import psycopg
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from review_agent.console.app import create_app  # noqa: E402
from review_agent.console.auth import bootstrap_admin  # noqa: E402
from review_agent.postgres.runtime import (  # noqa: E402
    PostgreSQLRuntime,
    PostgreSQLUnavailable,
)
from review_agent.postgres.migrations import runner  # noqa: E402
from review_agent.settings import PostgresDatabaseUrl  # noqa: E402

DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")
ORIGIN = "https://admin.example.test"
PASSWORD = "local-test-password-only"


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class AdminAPITests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        asyncio.run(
            bootstrap_admin(PostgresDatabaseUrl(DSN), "admin@example.com", PASSWORD)
        )
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        static = Path(directory.name)
        (static / "index.html").write_text("<html>Admin</html>")
        (static / "api-docs.html").write_text("<html>API reference</html>")
        self.app = create_app(
            PostgreSQLRuntime(PostgresDatabaseUrl(DSN)),
            public_url=ORIGIN,
            static_dir=static,
        )
        self.client = self.enterContext(
            TestClient(self.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
        )

    def test_registration_rejects_oversized_declared_and_streamed_bodies(self) -> None:
        for content, headers in (
            (b"{}", {"Content-Length": "1048577"}),
            (iter([b" " * 524288, b" " * 524288, b"{}"]), {}),
        ):
            with self.subTest(headers=headers):
                response = self.client.post(
                    "/api/auth/register",
                    content=content,
                    headers={"Content-Type": "application/json", **headers},
                )
                self.assertEqual(response.status_code, 413, response.text)
                self.assertEqual(response.json(), {"detail": "Request exceeds 1 MiB"})

    def test_disconnect_during_registration_upload_ends_without_a_response(self) -> None:
        receive = AsyncMock(side_effect=[
            {"type": "http.request", "body": b"{", "more_body": True},
            {"type": "http.disconnect"},
        ])
        send = AsyncMock()
        asyncio.run(self.app({
            "type": "http", "method": "POST", "scheme": "https",
            "path": "/api/auth/register", "query_string": b"",
            "headers": [(b"origin", ORIGIN.encode()), (b"host", ORIGIN.split("//")[1].encode())],
        }, receive, send))
        send.assert_not_awaited()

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

    @patch.dict(os.environ, {
        "REVIEW_AGENT_MODEL": "test-model",
        "REVIEW_AGENT_JOB_RETRY_SECONDS": "30",
        "REVIEW_AGENT_DOCUMENTATION_REVIEW_ENABLED": "false",
    })
    def test_settings_save_checks_defaults_even_when_only_history_inherits_them(self) -> None:
        self.login()
        path = "/api/settings"
        initial = self.client.get(path).json()
        body = {
            "expected_revision": 0,
            "expected_defaults_revision": initial["defaults_revision"],
            "settings": {**initial["settings"], "job_retry_seconds": 60},
            "reason": "Adjust retry delay",
        }
        for invalid in (None, "invalid"):
            request = {**body, "expected_defaults_revision": invalid}
            self.assertEqual(self.client.put(path, json=request).status_code, 422)
        with patch.dict(os.environ, REVIEW_AGENT_DOCUMENTATION_REVIEW_ENABLED="true"):
            self.assertEqual(self.client.put(path, json=body).status_code, 409)
        self.assertEqual(self.client.put(path, json=body).status_code, 200)

        # A revision from before the retry delay was configurable.
        with psycopg.connect(DSN) as connection:
            previous = connection.execute(
                """INSERT INTO review_agent.deployment_settings (settings, actor, reason)
                   SELECT settings - 'REVIEW_AGENT_JOB_RETRY_SECONDS', actor, reason
                   FROM review_agent.deployment_settings RETURNING id"""
            ).fetchone()
        assert previous is not None
        current = self.client.put(path, json={
            "expected_revision": previous[0], "settings": body["settings"], "reason": "Legacy client",
        }).json()
        body["expected_revision"] = current["id"]
        older = self.client.get(path, params={"before_id": current["id"]}).json()
        self.assertEqual(older["defaults_revision"], initial["defaults_revision"])
        self.assertEqual(older["history"][0]["settings"]["job_retry_seconds"], 30)
        stale = {**body, "expected_revision": previous[0], "settings": older["history"][0]["settings"]}
        self.assertEqual(self.client.put(path, json=stale).status_code, 409)
        os.environ["REVIEW_AGENT_JOB_RETRY_SECONDS"] = "47"
        self.assertEqual(self.client.put(path, json=body).status_code, 409)
        fresh = self.client.get(path).json()
        self.assertEqual(fresh["revision"], current["id"])
        self.assertEqual(fresh["settings"]["job_retry_seconds"], 60)
        self.assertEqual(fresh["history"][1]["settings"]["job_retry_seconds"], 47)
        self.assertNotEqual(fresh["defaults_revision"], initial["defaults_revision"])

    def test_repository_confirmations_require_the_observed_grant_when_supplied(self) -> None:
        from review_agent.postgres import github_app
        from tests import test_postgres_github_app

        self.login()
        installation = test_postgres_github_app.PostgreSQLGitHubAppTests("runTest").installation()
        with psycopg.connect(DSN) as connection, connection.transaction():
            # The two grants share both a transaction and its timestamp.
            for number in (9001, 9002):
                github_app.grant_repository_access(
                    connection, installation_id=installation.id,
                    provider_repository_id=number, full_name=f"CCimen/test-{number}",
                    actor="test", reason="Grant",
                )
        path = "/api/access/repositories"
        original, other = self.client.get(path).json()["items"]

        def enable(revision: str):
            return self.client.post(f"{path}/9001/enable", json={
                "expected_revision": revision, "profile": "standard", "reason": "Enable",
            })

        def disable(revision: str):
            return self.client.post(f"{path}/9001/disable", json={
                "expected_revision": revision, "reason": "Disable",
            })

        self.assertEqual(enable(other["revision"]).status_code, 409)
        first = enable(original["revision"]).json()
        self.assertTrue(first["enabled"])
        self.assertEqual(enable(original["revision"]).status_code, 409)
        paused = disable(first["revision"]).json()
        self.assertFalse(paused["enabled"])
        restored = enable(paused["revision"]).json()
        self.assertEqual(disable(first["revision"]).status_code, 409)
        self.assertEqual(self.client.get(path).json()["items"], [restored, other])

    def test_viewer_cannot_manage_users_and_logout_revokes_session(self) -> None:
        for path in (
            "/api/me",
            "/api/version",
            "/api/repositories",
            "/api/history",
            "/api/history/1",
            "/api/pull-requests",
            "/api/overview",
            "/api/usage",
            "/api/operations",
            "/api/operations/events",
            "/api/users",
            "/api/openapi.json",
            "/api/docs",
        ):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        self.assertEqual(
            self.client.post("/api/auth/register", json={}).status_code, 422
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                data={"username": "admin@example.com", "password": "incorrect"},
            ).status_code,
            400,
        )
        self.login()
        version = self.client.get("/api/version")
        self.assertEqual(version.status_code, 200)
        self.assertEqual(version.json(), {"version": "development", "revision": None})
        self.assertEqual(version.headers["cache-control"], "no-store")
        api_docs = self.client.get("/api/docs")
        self.assertEqual(api_docs.status_code, 200)
        self.assertIn("script-src 'self'", api_docs.headers["content-security-policy"])
        cookie = self.client.cookies.get("__Host-review_agent_session")
        self.assertTrue(cookie)
        self.assertEqual(self.client.get("/api/repositories").json()["items"], [])
        with patch(
            "review_agent.console.application.repositories",
            side_effect=PostgreSQLUnavailable("private database details"),
        ):
            unavailable = self.client.get("/api/repositories")
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.headers["cache-control"], "no-store")
        self.assertNotIn("private database details", unavailable.text)
        created = self.client.post(
            "/api/users",
            json={
                "email": "viewer@example.com",
                "password": PASSWORD,
                "role": "viewer",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        viewer = created.json()
        self.assertNotIn("hashed_password", viewer)
        users = self.client.get("/api/users?limit=1").json()
        self.assertEqual(users["total"], 2)
        self.assertEqual(users["admin_count"], 1)
        self.assertEqual(len(users["items"]), 1)
        self.assertTrue(users["has_more"])
        beyond = self.client.get("/api/users?offset=5").json()
        self.assertEqual((beyond["items"], beyond["total"]), ([], 2))
        self.assertEqual(self.client.get("/api/users").status_code, 200)
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 204)
        self.assertEqual(
            self.client.get(
                "/api/me", headers={"Cookie": f"__Host-review_agent_session={cookie}"}
            ).status_code,
            401,
        )
        self.login("viewer@example.com")
        self.assertEqual(self.client.get("/api/me").json()["role"], "viewer")
        self.assertEqual(self.client.get("/api/history").status_code, 200)
        self.assertEqual(self.client.get("/api/history/1").status_code, 404)
        self.assertEqual(self.client.get("/api/history/0").status_code, 422)
        self.assertEqual(self.client.get("/api/history/1?before_id=0").status_code, 422)
        self.assertEqual(self.client.get("/history/1").status_code, 200)
        self.assertEqual(self.client.get("/documentation").status_code, 200)
        self.assertEqual(self.client.get("/api/pull-requests").status_code, 200)
        self.assertEqual(self.client.get("/api/overview").status_code, 200)
        self.assertEqual(self.client.get("/api/usage").status_code, 403)
        self.assertEqual(self.client.get("/api/operations").status_code, 403)
        self.assertEqual(self.client.get("/api/operations/events").status_code, 403)
        self.assertEqual(self.client.get("/api/users").status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/users",
                json={
                    "email": "intruder@example.com",
                    "password": PASSWORD,
                    "role": "admin",
                },
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/users/{viewer['id']}", json={"role": "admin"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/api/auth/logout", headers={"Origin": "https://other.example"}
            ).status_code,
            403,
        )
        for query in (
            "days=0",
            "limit=101",
            "status=unknown",
            "repository=invalid",
            "before_id=-1",
        ):
            for path in ("/api/history", "/api/pull-requests"):
                self.assertEqual(
                    self.client.get(f"{path}?{query}").status_code, 422, query
                )

    def test_overview_window_and_empty_operations(self) -> None:
        self.login()
        response = self.client.get("/api/overview")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["lifetime"]["published_reviews"], 0)
        self.assertEqual(response.json()["repository_count"], 0)
        self.assertIsNone(response.json()["window"]["total_tokens"])
        operations = self.client.get("/api/operations")
        self.assertEqual(operations.status_code, 200, operations.text)
        self.assertEqual(operations.json()["workers"], [])
        self.assertEqual(len(operations.json()["queues"]), 3)
        for query in (
            "start=2026-01-01T00:00:00Z",
            "start=2026-01-01T00:00:00&end=2026-02-01T00:00:00Z",
            "start=2026-02-01T00:00:00Z&end=2026-01-01T00:00:00Z",
            "start=2025-01-01T00:00:00Z&end=2026-09-01T00:00:00Z",
        ):
            self.assertEqual(
                self.client.get(f"/api/overview?{query}").status_code, 422, query
            )

    def test_usage_requires_current_platform_admin_access_and_bounded_filters(
        self,
    ) -> None:
        self.login()
        response = self.client.get("/api/usage")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["items"], [])
        self.assertEqual(response.json()["totals"]["requests"], 0)
        self.assertIsNone(response.json()["totals"]["total_tokens"])
        for query in (
            "dimension=invalid",
            "sort=invalid",
            "limit=101",
            "offset=10001",
            "repository=invalid",
            "search=" + "x" * 201,
            "start=2026-01-01T00:00:00Z",
            "start=2026-01-01T00:00:00&end=2026-02-01T00:00:00Z",
            "start=2025-01-01T00:00:00Z&end=2026-09-01T00:00:00Z",
        ):
            self.assertEqual(
                self.client.get(f"/api/usage?{query}").status_code, 422, query
            )
        created = self.client.post(
            "/api/users",
            json={
                "email": "usage-admin@example.com",
                "password": PASSWORD,
                "role": "admin",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.login("usage-admin@example.com")
        for dimension in ("requester", "admission_team"):
            response = self.client.get(f"/api/usage?dimension={dimension}")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["dimension"], dimension)
        # A session created while privileged must not retain access after demotion.
        with psycopg.connect(DSN) as connection:
            connection.execute(
                "UPDATE review_agent.admin_users SET is_superuser = false WHERE id = %s",
                (created.json()["id"],),
            )
        self.assertEqual(self.client.get("/api/usage").status_code, 403)
        self.assertEqual(
            self.client.get("/api/usage?dimension=admission_team").status_code, 403
        )

    def test_disabling_or_resetting_account_revokes_sessions_and_preserves_last_admin(
        self,
    ) -> None:
        self.login()
        own_id = self.client.get("/api/me").json()["id"]
        self.assertEqual(
            self.client.patch(
                f"/api/users/{own_id}", json={"role": "viewer"}
            ).status_code,
            409,
        )
        created = self.client.post(
            "/api/users",
            json={
                "email": "viewer@example.com",
                "password": PASSWORD,
                "role": "viewer",
            },
        ).json()
        admin_cookie = self.client.cookies.get("__Host-review_agent_session")
        self.login("viewer@example.com")
        viewer_cookie = self.client.cookies.get("__Host-review_agent_session")
        admin_headers = {"Cookie": f"__Host-review_agent_session={admin_cookie}"}
        response = self.client.patch(
            f"/api/users/{created['id']}",
            json={"password": "replacement-test-password"},
            headers=admin_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            self.client.get(
                "/api/me",
                headers={"Cookie": f"__Host-review_agent_session={viewer_cookie}"},
            ).status_code,
            401,
        )
        self.login("viewer@example.com", "replacement-test-password")
        response = self.client.patch(
            f"/api/users/{created['id']}", json={"active": False}, headers=admin_headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get("/api/me").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                data={
                    "username": "viewer@example.com",
                    "password": "replacement-test-password",
                },
            ).status_code,
            400,
        )

    def test_password_change_requires_current_password_and_revokes_session(
        self,
    ) -> None:
        self.login()
        before = self.client.get("/api/me").json()["access_revision"]
        self.authorize_audit()
        invalid = self.client.post(
            "/api/account/password",
            json={"current_password": PASSWORD, "password": "too-short"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn(PASSWORD, invalid.text)
        self.assertNotIn("too-short", invalid.text)
        self.assertEqual(
            self.client.post(
                "/api/account/password",
                json={
                    "current_password": "incorrect",
                    "password": "replacement-test-password",
                },
            ).status_code,
            400,
        )
        changed = self.client.post(
            "/api/account/password",
            json={
                "current_password": PASSWORD,
                "password": "replacement-test-password",
            },
        )
        self.assertEqual(changed.status_code, 204, changed.text)
        self.assertEqual(self.client.get("/api/me").status_code, 401)
        self.assertEqual(
            self.client.post(
                "/api/auth/login",
                data={"username": "admin@example.com", "password": PASSWORD},
            ).status_code,
            400,
        )
        self.login(password="replacement-test-password")
        self.assertEqual(
            self.client.get("/api/me").json()["access_revision"], before + 1
        )
        self.assertEqual(self.client.get("/api/audit").status_code, 403)

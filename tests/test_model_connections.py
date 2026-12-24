from __future__ import annotations

import json
import os
import traceback
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

import psycopg

from tests import test_admin_api
from review_agent.review import contract as review_contract
from review_agent.domain.model_connections import (
    AccountAvailability,
    ModelProvider,
    RuntimeAccount,
)
from review_agent.hermes.control import (
    Cancellation,
    HermesControlError,
    LoginSession,
    ManagedRuntimeStatus,
    ProviderModel,
)
from review_agent.hermes.control_endpoints import (
    ConnectionConfigurationError,
    ManagedControl,
    load_controls,
)
from review_agent.hermes.quota import (
    AccountQuota,
    ManagedQuota,
    ObservedQuota,
    QuotaSnapshot,
)


class ConnectionConfigurationTests(unittest.TestCase):
    def test_invalid_shared_control_names_the_setting(self) -> None:
        for endpoint in (
            "hermes.test/api", "[::1", "hermes.test:private-value",
            "hermes..test", "x" * 64 + ".test",
            "hermes.test:65536", "[::1]9120", "extra[::1]",
        ):
            with self.subTest(endpoint=endpoint):
                with self.assertRaisesRegex(
                    ConnectionConfigurationError, "REVIEW_AGENT_HERMES_CONTROL_URL"
                ) as error:
                    load_controls(
                        {
                            "REVIEW_AGENT_HERMES_CONTROL_URL": f"http://{endpoint}",
                            "REVIEW_AGENT_HERMES_CONTROL_TOKEN": "local-test-control-token",
                        }
                    )
                self.assertNotIn(
                    "private-value", "".join(traceback.format_exception(error.exception))
                )

    def test_catalog_read_errors_are_distinguishable_from_bad_credentials(self) -> None:
        self.assertIsNone(load_controls({"REVIEW_AGENT_HERMES_CONTROL_URL": "\n"})["shared"].client)
        catalog = Path(self.enterContext(TemporaryDirectory())) / "connections.json"
        config = {"REVIEW_AGENT_CONNECTIONS_FILE": str(catalog)}
        with self.assertRaisesRegex(ConnectionConfigurationError, "Cannot read"):
            load_controls(config)
        catalog.write_text("[", encoding="utf-8")
        with self.assertRaisesRegex(ConnectionConfigurationError, "valid JSON"):
            load_controls(config)
        with self.assertRaisesRegex(ConnectionConfigurationError, "CONTROL_TOKEN"):
            load_controls({
                "REVIEW_AGENT_HERMES_CONTROL_URL": "https://hermes.test",
                "REVIEW_AGENT_HERMES_CONTROL_TOKEN": "x" * 4097,
            })

    def test_catalog_compares_normalized_origins_between_dedicated_connections(self) -> None:
        catalog = Path(self.enterContext(TemporaryDirectory())) / "connections.json"
        rows = [
            {"key": "one", "control_url": "https://HERMES.test:443/", "token_env": "FIRST"},
            {"key": "two", "control_url": "https://hermes.test", "token_env": "SECOND"},
        ]
        catalog.write_text(json.dumps(rows), encoding="utf-8")
        with self.assertRaisesRegex(ConnectionConfigurationError, "multiple connections"):
            load_controls({
                "REVIEW_AGENT_CONNECTIONS_FILE": str(catalog),
                "FIRST": "test-one",
                "SECOND": "test-two",
            })

    def test_catalog_requires_distinct_valid_control_origins_including_shared(self) -> None:
        catalog = Path(self.enterContext(TemporaryDirectory())) / "connections.json"

        def load(shared: str, origin: str) -> dict[str, ManagedControl]:
            row = {"key": "other", "control_url": origin, "token_env": "OTHER_TOKEN"}
            catalog.write_text(json.dumps([row]), encoding="utf-8")
            return load_controls(
                {
                    "REVIEW_AGENT_HERMES_CONTROL_URL": shared,
                    "REVIEW_AGENT_HERMES_CONTROL_TOKEN": "local-test-control-token",
                    "REVIEW_AGENT_CONNECTIONS_FILE": str(catalog),
                    "OTHER_TOKEN": "local-test-other-token",
                }
            )

        for shared, origin in (
            ("https://hermes.test", "https://HERMES.test:443/"),
            ("http://hermes.test:80", "http://hermes.test"),
            ("https://bücher.xn--p1ai", "https://xn--bcher-kva.xn--p1ai"),
            ("http://[::1]:9120", "http://[0:0:0:0:0:0:0:1]:9120"),
            ("http://[fe80::1%25Net0]", "http://[fe80::1%Net0]"),
        ):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(ConnectionConfigurationError, "multiple connections"):
                    load(shared, origin)

        for origin in (
            "http://other.test:private-value",
            "http://other.test:0",
            "http://other.test:",
            "https://faß.test",
        ):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(ConnectionConfigurationError, "control_url") as error:
                    load("http://hermes.test", origin)
                self.assertNotIn(
                    "private-value", "".join(traceback.format_exception(error.exception))
                )

        controls = load("http://[::1]:9120\r\n", "http://[::1]:9121")
        self.assertEqual(set(controls), {"shared", "other"})
        with self.assertRaisesRegex(ConnectionConfigurationError, "Catalog control token"):
            load_controls({
                "REVIEW_AGENT_CONNECTIONS_FILE": str(catalog),
                "OTHER_TOKEN": "invalid\x00token",
            })


@unittest.skipUnless(
    os.environ.get("REVIEW_AGENT_POSTGRES_DSN"), "requires isolated PostgreSQL"
)
class ModelConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        # A deployment always names its review model.
        environment = patch.dict(os.environ, {"REVIEW_AGENT_MODEL": "test-review-model"})
        environment.start()
        self.addCleanup(environment.stop)
        contract = review_contract.load_packaged_contract(
            "default-standard",
            environment={
                "HERMES_IMAGE": "hermes@sha256:" + "a" * 64,
                "REVIEW_AGENT_MODEL": "test-review-model",
            },
        )
        self.observed = ManagedRuntimeStatus(
            "payments",
            UUID(int=12),
            contract,
            (
                RuntimeAccount(
                    ModelProvider.CODEX, AccountAvailability.AVAILABLE, 1, "a" * 64
                ),
                RuntimeAccount(
                    ModelProvider.ANTHROPIC, AccountAvailability.DISCONNECTED, 0, None
                ),
            ),
        )
        self.control = Mock()
        self.control.managed_status.return_value = self.observed
        self.control.start_codex_login.return_value = LoginSession(
            "s" * 32,
            "pending",
            "TEST-CODE",
            "https://auth.openai.com/codex/device",
            600,
            5,
        )
        self.control.poll_codex_login.return_value = LoginSession(
            "s" * 32, "approved", None, None, None, 5
        )
        self.control.cancel_codex_login.return_value = Cancellation(True, "s" * 32)
        self.control.models.return_value = (
            ProviderModel("openai-codex", "allowed-model"),
            ProviderModel("openai-codex", "second-model"),
        )
        self.enterContext(
            patch(
                "review_agent.hermes.control_endpoints.load_controls",
                return_value={
                    "shared": ManagedControl("shared", None),
                    "payments": ManagedControl("payments", self.control),
                },
            )
        )
        self.fixture = test_admin_api.AdminAPITests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.login()
        self.client = self.fixture.client
        self.team = self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Onboard"}
        ).json()

    def create_connection(self) -> dict[str, object]:
        response = self.client.post(
            "/api/model-connections",
            json={
                "runtime_key": "payments",
                "name": "Payments account",
                "team_id": self.team["id"],
                "allowed_routes": [
                    {
                        "provider": "openai-codex",
                        "model": "allowed-model",
                        "reasoning_efforts": ["high"],
                    }
                ],
                "reason": "Dedicated account",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_failed_connection_status_prevents_enable_and_reconcile(self) -> None:
        managed = self.create_connection()
        path = f"/api/model-connections/{managed['id']}"
        self.control.managed_status.side_effect = HermesControlError("private response")
        for action, extra in (("enabled", {"enabled": True}), ("reconcile", {})):
            with self.subTest(action=action):
                result = self.client.post(
                    f"{path}/{action}",
                    json={"expected_revision": managed["revision"], "reason": "Resume", **extra},
                )
                self.assertEqual(result.status_code, 502, result.text)
                self.assertNotIn("private response", result.text)
                self.assertEqual(result.headers.get("Review-Agent-Write-Status"), "not-started")
                self.assertEqual(self.client.get(path).json()["revision"], managed["revision"])

    def test_connection_lists_hermes_models_without_restricting_choices(self) -> None:
        managed = self.create_connection()
        path = f"/api/model-connections/{managed['id']}"
        listed = self.client.get(path + "/models")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(
            [item["model"] for item in listed.json()],
            ["allowed-model", "second-model"],
        )
        # Hermes' list only suggests models, so an unlisted exact name is saved.
        added = self.client.patch(
            path,
            json={
                "name": "Payments account",
                "allowed_routes": [
                    {"provider": "openai-codex", "model": "unlisted-model", "reasoning_efforts": ["high"]}
                ],
                "expected_revision": 1,
                "reason": "Adjust models",
            },
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.control.models.side_effect = HermesControlError("unavailable")
        self.assertEqual(self.client.get(path + "/models").status_code, 502)

    def test_pause_preview_bounds_inherited_teams_after_scope(self) -> None:
        path = "/api/model-connections/1/pause-impact"
        selected = f"{path}?team_id={self.team['id']}"
        initial = self.client.get(selected)
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json()["team_names"], ["Payments"])
        self.assertFalse(initial.json()["has_more"])
        with psycopg.connect(test_admin_api.DSN) as database:
            database.execute(
                "INSERT INTO review_agent.team_model_policies (team_id) VALUES (%s)",
                (self.team["id"],),
            )
            database.execute(
                """INSERT INTO review_agent.teams (name)
                   SELECT 'Other ' || i FROM generate_series(1, 10) i"""
            )
            late_team, = database.execute(
                "INSERT INTO review_agent.teams (name) VALUES ('Last team') RETURNING id"
            ).fetchone()
        self.assertEqual(self.client.get(selected).json(), initial.json())
        all_teams = self.client.get(path).json()
        self.assertEqual(len(all_teams["team_names"]), 10)
        self.assertTrue(all_teams["has_more"])
        self.assertEqual(
            self.client.get(f"{path}?team_id={late_team}").json(),
            {**initial.json(), "team_names": ["Last team"]},
        )

        # A team maintainer can see the inherited connection, not its other teams.
        email = "maintainer@example.com"
        self.client.post(
            "/api/users", json={"email": email, "password": test_admin_api.PASSWORD}
        ).raise_for_status()
        self.client.put(
            f"/api/teams/{self.team['id']}/members",
            json={"email": email, "role": "maintainer", "reason": "Maintain"},
        ).raise_for_status()
        self.fixture.login(email)
        self.assertEqual(self.client.get("/api/model-connections/1").status_code, 200)
        denied = self.client.get(path)
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("Other 1", denied.text)

    def test_owned_connection_permissions_policy_and_audit(self) -> None:
        managed = self.create_connection()
        connection_id = managed["id"]
        preview = f"/api/model-connections/{connection_id}/pause-impact"
        self.assertEqual(self.client.get(preview).json()["team_names"], [])
        response = self.client.post(
            f"/api/model-connections/{connection_id}/enabled",
            json={
                "enabled": True,
                "expected_revision": managed["revision"],
                "reason": "Account verified",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        policy = self.client.put(
            f"/api/teams/{self.team['id']}/model-policy",
            json={
                "connection_id": connection_id,
                "provider": "openai-codex",
                "model": "allowed-model",
                "reasoning_effort": "high",
                "expected_revision": 0,
                "reason": "Team default",
            },
        )
        self.assertEqual(policy.status_code, 200, policy.text)
        self.assertEqual(policy.json()["effective_model"], "allowed-model")
        self.assertEqual(
            self.client.get("/api/model-connections/1/pause-impact").json()["team_names"],
            [],
        )
        for email, role in (
            ("maintainer@example.com", "maintainer"),
            ("reader@example.com", "viewer"),
        ):
            self.client.post(
                "/api/users", json={"email": email, "password": test_admin_api.PASSWORD}
            )
            self.client.put(
                f"/api/teams/{self.team['id']}/members",
                json={"email": email, "role": role, "reason": "Team access"},
            )
        self.fixture.login("reader@example.com")
        self.assertEqual(self.client.get(preview).status_code, 403)
        self.assertEqual(
            self.client.get(f"/api/model-connections/{connection_id}").status_code, 200
        )
        self.assertEqual(
            self.client.post(
                f"/api/model-connections/{connection_id}/enabled",
                json={"enabled": False, "expected_revision": 2, "reason": "Pause"},
            ).status_code,
            403,
        )
        self.fixture.login("maintainer@example.com")
        self.assertEqual(
            self.client.get(preview).json(),
            {"team_names": ["Payments"], "has_more": False, "revision": 2},
        )
        self.assertEqual(
            self.client.get("/api/model-connections/1/pause-impact").status_code, 404
        )
        response = self.client.post(
            f"/api/model-connections/{connection_id}/enabled",
            json={
                "enabled": False,
                "expected_revision": 2,
                "reason": "Pause for reconnect",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get("/api/model-connections/1").status_code, 404)
        self.assertEqual(self.client.get("/api/audit").status_code, 403)
        self.fixture.login()
        self.fixture.authorize_audit()
        events = self.client.get("/api/audit?action=connection_updated").json()["items"]
        self.assertEqual(events[0]["actor_email"], "maintainer@example.com")
        self.assertEqual(events[0]["team_id"], self.team["id"])

    def test_quota_is_visible_to_members_and_bound_to_the_verified_account(
        self,
    ) -> None:
        managed = self.create_connection()
        connection_id = managed["id"]
        self.client.post(
            f"/api/model-connections/{connection_id}/enabled",
            json={
                "enabled": True,
                "expected_revision": 1,
                "reason": "Verify account",
            },
        ).raise_for_status()
        for email in ("reader@example.com", "outsider@example.com"):
            self.client.post(
                "/api/users",
                json={
                    "email": email,
                    "password": test_admin_api.PASSWORD,
                },
            ).raise_for_status()
        self.client.put(
            f"/api/teams/{self.team['id']}/members",
            json={
                "email": "reader@example.com",
                "role": "viewer",
                "reason": "Read quota",
            },
        ).raise_for_status()
        quota = AccountQuota(
            ModelProvider.CODEX,
            QuotaSnapshot(1788897600, "Pro", (), 0, None, None),
            False,
            False,
            1788897900,
            None,
        )
        observed = ManagedQuota(
            "payments", UUID(int=12), ObservedQuota("a" * 64, quota)
        )
        self.control.quota.return_value = observed
        path = f"/api/model-connections/{connection_id}/quota/openai-codex"
        self.fixture.login("outsider@example.com")
        self.assertEqual(self.client.get(path).status_code, 404)
        self.control.quota.assert_not_called()
        self.fixture.login("reader@example.com")
        result = self.client.get(path + "?refresh=true")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["snapshot"]["reset_credits_available"], 0)
        self.assertNotIn("a" * 64, result.text)
        self.assertNotIn("identity", result.text)
        self.control.quota.return_value = ManagedQuota(
            "payments", UUID(int=12), ObservedQuota("b" * 64, quota)
        )
        mismatch = self.client.get(path)
        self.assertEqual(mismatch.status_code, 409, mismatch.text)

        def revoke(*_args: object, **_kwargs: object) -> ManagedQuota:
            with psycopg.connect(os.environ["REVIEW_AGENT_POSTGRES_DSN"]) as db:
                db.execute(
                    "DELETE FROM review_agent.team_members WHERE team_id = %s",
                    (self.team["id"],),
                )
            return observed

        self.control.quota.side_effect = revoke
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_team_policy_checks_the_selected_connection_before_assignment(self) -> None:
        managed = self.create_connection()
        path = f"/api/model-connections/{managed['id']}"
        enabled = self.client.post(
            path + "/enabled",
            json={"enabled": True, "expected_revision": 1, "reason": "Verify"},
        ).raise_for_status().json()
        policy_path = f"/api/teams/{self.team['id']}/model-policy"
        original = self.client.get(policy_path).json()
        draft = {
            "connection_id": managed["id"],
            "expected_revision": original["revision"],
            "expected_connection_revision": enabled["revision"],
            "reason": "Assign dedicated account",
        }
        updated = self.client.patch(
            path,
            json={
                "name": enabled["name"],
                "allowed_routes": enabled["allowed_routes"],
                "max_concurrency": enabled["max_concurrency"] + 1,
                "expected_revision": enabled["revision"],
                "reason": "Increase capacity",
            },
        ).raise_for_status().json()

        rejected = self.client.put(policy_path, json=draft)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(self.client.get(policy_path).json(), original)
        self.fixture.authorize_audit()
        events = self.client.get("/api/audit?action=settings_updated").json()["items"]
        self.assertEqual(events, [])

        draft["expected_connection_revision"] = updated["revision"]
        saved = self.client.put(policy_path, json=draft)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["connection_id"], managed["id"])

    def test_capacity_changes_require_platform_access_and_keep_omitted_values(
        self,
    ) -> None:
        managed = self.create_connection()
        path = f"/api/model-connections/{managed['id']}"
        change = {
            "name": managed["name"],
            "allowed_routes": managed["allowed_routes"],
            "expected_revision": 1,
            "max_concurrency": 2,
            "reason": "Limit shared worker load",
        }
        updated = self.client.patch(path, json=change)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["max_concurrency"], 2)
        self.client.post(
            path + "/enabled",
            json={"enabled": True, "expected_revision": 2, "reason": "Verify"},
        ).raise_for_status()
        policy_path = f"/api/teams/{self.team['id']}/model-policy"
        policy = {
            "connection_id": managed["id"],
            "expected_revision": 0,
            "max_concurrency": 1,
            "reason": "Team capacity",
        }
        saved = self.client.put(policy_path, json=policy)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["max_concurrency"], 1)
        self.client.post(
            "/api/users",
            json={
                "email": "maintainer@example.com",
                "password": test_admin_api.PASSWORD,
            },
        ).raise_for_status()
        self.client.put(
            f"/api/teams/{self.team['id']}/members",
            json={
                "email": "maintainer@example.com",
                "role": "maintainer",
                "reason": "Maintain",
            },
        ).raise_for_status()
        self.fixture.login("maintainer@example.com")
        policy["expected_revision"] = 1
        policy["max_concurrency"] = 3
        self.assertEqual(self.client.put(policy_path, json=policy).status_code, 403)
        del policy["max_concurrency"]
        unchanged = self.client.put(policy_path, json=policy)
        self.assertEqual(unchanged.status_code, 200, unchanged.text)
        self.assertEqual(unchanged.json()["max_concurrency"], 1)
        policy["max_concurrency"] = 0
        self.assertEqual(self.client.put(policy_path, json=policy).status_code, 422)

    def test_login_is_bound_to_initiator_and_rechecks_permission(self) -> None:
        managed = self.create_connection()
        connection_id = managed["id"]
        user = self.client.post(
            "/api/users",
            json={
                "email": "maintainer@example.com",
                "password": test_admin_api.PASSWORD,
            },
        ).json()
        self.client.put(
            f"/api/teams/{self.team['id']}/members",
            json={"email": user["email"], "role": "maintainer", "reason": "Maintain"},
        )
        self.fixture.login(user["email"])
        response = self.client.post(
            f"/api/model-connections/{connection_id}/login",
            json={"expected_revision": 1, "reason": "Reconnect"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        session = response.json()
        self.assertEqual(session["user_code"], "TEST-CODE")
        self.assertNotEqual(session["id"], "s" * 32)
        self.fixture.login()
        path = f"/api/model-connections/{connection_id}/login/{session['id']}"
        self.assertEqual(self.client.post(path + "/poll").status_code, 403)
        self.client.post(
            f"/api/teams/{self.team['id']}/members/{user['id']}/remove",
            json={"reason": "Revoke"},
        )
        self.fixture.login(user["email"])
        self.assertEqual(self.client.post(path + "/poll").status_code, 404)
        self.control.poll_codex_login.assert_not_called()

    def test_approved_cancelled_and_uncertain_login_are_explicit_and_audited(
        self,
    ) -> None:
        managed = self.create_connection()
        connection_id = managed["id"]
        prefix = f"/api/model-connections/{connection_id}"
        start = self.client.post(
            prefix + "/login", json={"expected_revision": 1, "reason": "Connect"}
        )
        self.assertEqual(start.status_code, 200, start.text)
        early = self.client.post(prefix + f"/login/{start.json()['id']}/poll")
        self.assertEqual(early.json()["status"], "pending")
        self.control.poll_codex_login.assert_not_called()
        with psycopg.connect(os.environ["REVIEW_AGENT_POSTGRES_DSN"]) as connection:
            connection.execute(
                "UPDATE review_agent.model_login_sessions SET poll_after = statement_timestamp() WHERE id = %s",
                (start.json()["id"],),
            )
        response = self.client.post(prefix + f"/login/{start.json()['id']}/poll")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "approved")
        current = self.client.get(prefix).json()
        self.assertEqual(current["state"], "disabled")
        self.assertTrue(
            next(
                account
                for account in current["accounts"]
                if account["provider"] == "openai-codex"
            )["verified"]
        )
        started = self.client.post(
            prefix + "/login",
            json={"expected_revision": current["revision"], "reason": "Cancel example"},
        ).json()
        cancelled = self.client.post(prefix + f"/login/{started['id']}/cancel")
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["status"], "cancelled")
        current = self.client.get(prefix).json()
        self.control.start_codex_login.side_effect = HermesControlError(
            "secret upstream response"
        )
        uncertain = self.client.post(
            prefix + "/login",
            json={
                "expected_revision": current["revision"],
                "reason": "Reconnect timeout",
            },
        )
        self.assertEqual(uncertain.status_code, 502, uncertain.text)
        self.assertNotIn("secret upstream", uncertain.text)
        self.assertNotIn("Review-Agent-Write-Status", uncertain.headers)
        current = self.client.get(prefix).json()
        self.assertEqual(current["state"], "needs_attention")
        rejected = self.client.post(
            prefix + "/enabled",
            json={
                "enabled": True,
                "expected_revision": current["revision"],
                "reason": "Try enable",
            },
        )
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.fixture.authorize_audit()
        events = self.client.get("/api/audit?action=provider_login").json()["items"]
        self.assertEqual(events[0]["outcome"], "failed")
        self.assertIn("succeeded", {event["outcome"] for event in events})
        self.assertNotIn("TEST-CODE", str(events))

    def test_expiry_cancels_remote_login_and_recovery_requires_a_new_runtime(
        self,
    ) -> None:
        from dataclasses import replace

        managed = self.create_connection()
        prefix = f"/api/model-connections/{managed['id']}"
        started = self.client.post(
            prefix + "/login",
            json={
                "expected_revision": managed["revision"],
                "reason": "Reconnect the account",
            },
        ).json()
        with psycopg.connect(test_admin_api.DSN) as connection:
            connection.execute(
                "UPDATE review_agent.model_login_sessions SET expires_at = now() - interval '1 second', poll_after = now() - interval '1 second' WHERE id = %s",
                (started["id"],),
            )
        expired = self.client.post(prefix + f"/login/{started['id']}/poll")
        self.assertEqual(expired.status_code, 200, expired.text)
        self.assertEqual(expired.json()["status"], "expired")
        self.control.cancel_codex_login.assert_called_once_with("s" * 32)
        self.control.poll_codex_login.assert_not_called()
        current = self.client.get(prefix).json()
        self.assertEqual(current["state"], "disabled")
        self.control.start_codex_login.side_effect = HermesControlError(
            "Provider did not answer"
        )
        result = self.client.post(
            prefix + "/login",
            json={
                "expected_revision": current["revision"],
                "reason": "Try the login again",
            },
        )
        self.assertEqual(result.status_code, 502, result.text)
        current = self.client.get(prefix).json()
        recovery = {
            "expected_revision": current["revision"],
            "reason": "Restarted Hermes and its provider control",
            "runtime_restarted": True,
        }
        self.assertEqual(
            self.client.post(prefix + "/reconcile", json=recovery).status_code, 409
        )
        self.control.managed_status.return_value = replace(
            self.observed, instance_id=UUID(int=13)
        )
        recovered = self.client.post(prefix + "/reconcile", json=recovery)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["state"], "disabled")
        self.assertIsNone(recovered.json()["active_login_id"])
        self.assertTrue(
            next(
                account
                for account in recovered.json()["accounts"]
                if account["provider"] == "openai-codex"
            )["verified"]
        )

    def test_account_replacement_is_explicit_and_increments_the_recorded_revision(
        self,
    ) -> None:
        from dataclasses import replace

        managed = self.create_connection()
        prefix = f"/api/model-connections/{managed['id']}"
        current = self.client.post(
            prefix + "/enabled",
            json={
                "enabled": True,
                "expected_revision": managed["revision"],
                "reason": "Enable the verified account",
            },
        ).json()
        with psycopg.connect(os.environ["REVIEW_AGENT_POSTGRES_DSN"]) as connection:
            connection.execute(
                "UPDATE review_agent.model_accounts SET quota_observed_at = statement_timestamp(), quota_wait_until = statement_timestamp() + interval '5 minutes' WHERE connection_id = %s AND provider = 'openai-codex'",
                (managed["id"],),
            )
        current = self.client.post(
            prefix + "/enabled",
            json={
                "enabled": False,
                "expected_revision": current["revision"],
                "reason": "Replace the provider account",
            },
        ).json()
        self.control.managed_status.return_value = replace(
            self.observed,
            accounts=(
                replace(self.observed.accounts[0], identity_sha256="b" * 64),
                self.observed.accounts[1],
            ),
        )
        blocked = self.client.post(
            prefix + "/enabled",
            json={
                "enabled": True,
                "expected_revision": current["revision"],
                "reason": "Try enabling the changed account",
            },
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)
        reconciled = self.client.post(
            prefix + "/reconcile",
            json={
                "expected_revision": current["revision"],
                "reason": "Record the operator-installed replacement account",
            },
        )
        self.assertEqual(reconciled.status_code, 200, reconciled.text)
        account = next(
            item
            for item in reconciled.json()["accounts"]
            if item["provider"] == "openai-codex"
        )
        self.assertEqual(account["revision"], 2)
        self.assertEqual(reconciled.json()["state"], "disabled")
        with psycopg.connect(os.environ["REVIEW_AGENT_POSTGRES_DSN"]) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT quota_observed_at, quota_wait_until FROM review_agent.model_accounts WHERE connection_id = %s AND provider = 'openai-codex'",
                    (managed["id"],),
                ).fetchone(),
                (None, None),
            )

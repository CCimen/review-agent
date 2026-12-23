from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta

import psycopg

from tests import test_admin_api, test_postgres_reporting_cli
from unittest.mock import Mock, patch

from review_agent.postgres.runtime import PostgreSQLRuntime
from review_agent.postgres import github_app
from review_agent.settings import PostgresDatabaseUrl


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


@unittest.skipUnless(DSN, "requires an isolated PostgreSQL test database")
class AdminTeamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = test_admin_api.AdminAPITests("runTest")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.client = self.fixture.client
        self.fixture.login()

    def test_repository_review_requesters_can_be_added_and_revoked(self) -> None:
        helper = test_postgres_reporting_cli.PostgreSQLOperatorReportingTests("runTest")
        helper.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        helper.runtime.open()
        self.addCleanup(helper.runtime.close)
        helper.repository = "example/payments"
        helper.provider_repository_id = 930
        helper.register_repository()
        with helper.runtime.transaction() as connection:
            installation = github_app.sync_installation(connection, github_app.InstallationDefinition(
                provider_installation_id=7001, account_id=8001, account_login="example",
                account_type=github_app.AccountType.ORGANIZATION,
                repository_selection=github_app.RepositorySelection.SELECTED,
                contents_permission=github_app.PermissionLevel.READ,
                issues_permission=github_app.PermissionLevel.WRITE,
                pull_requests_permission=github_app.PermissionLevel.WRITE,
            ))
            granted = github_app.grant_repository_access(connection,
                installation_id=installation.id, provider_repository_id=930,
                full_name="example/payments", actor="test", reason="Test setup")
            github_app.enable_repository(connection, repository_id=granted.repository_id,
                profile_key="default-standard", trigger_mode=github_app.TriggerMode.MANUAL,
                actor="test", reason="Test setup")
        repository_id = self.client.get("/api/repositories").json()["items"][0]["repository_id"]
        path = f"/api/repositories/{repository_id}/review-requesters"
        authenticator = Mock()
        authenticator.installation_json.return_value = {
            "id": 5001, "login": "CCimen", "type": "User"
        }
        with patch(
            "review_agent.console.api.repository_requests.readiness.github_app_authenticator",
            return_value=authenticator,
        ):
            added = self.client.post(path, json={"login": "CCimen"})
            duplicate = self.client.post(path, json={"login": "CCimen"})
            authenticator.installation_json.return_value["type"] = "Organization"
            invalid = self.client.post(path, json={"login": "CCimen"})
        self.assertEqual(added.status_code, 201, added.text)
        self.assertEqual(duplicate.status_code, 201, duplicate.text)
        self.assertEqual(invalid.status_code, 502, invalid.text)
        self.assertEqual(added.json()["github_user_id"], 5001)
        listed = self.client.get(path).json()
        self.assertTrue(listed["can_manage"])
        self.assertEqual([item["github_login"] for item in listed["items"]], ["CCimen"])
        team_id = self.client.post("/api/teams", json={"name": "Payments", "reason": "Test team"}).json()["id"]
        for email, role in (("maintainer@example.com", "maintainer"), ("reader@example.com", "viewer")):
            self.client.post("/api/users", json={"email": email, "password": test_admin_api.PASSWORD})
            self.client.put(f"/api/teams/{team_id}/members", json={"email": email, "role": role, "reason": "Test membership"})
        self.client.post("/api/users", json={"email": "outsider@example.com", "password": test_admin_api.PASSWORD})
        actor_id = self.client.get("/api/me").json()["id"]
        with helper.runtime.transaction() as connection:
            connection.execute("""INSERT INTO review_agent.team_repositories
                (repository_id, team_id, assigned_by) VALUES (%s, %s, %s)""", (repository_id, team_id, actor_id))
        self.fixture.login("outsider@example.com")
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post(f"{path}/5001/revoke").status_code, 404)
        self.fixture.login("reader@example.com")
        self.assertFalse(self.client.get(path).json()["can_manage"])
        self.assertEqual(self.client.post(f"{path}/5001/revoke").status_code, 403)
        with patch("review_agent.console.api.repository_requests.readiness.github_app_authenticator", return_value=authenticator):
            self.assertEqual(self.client.post(path, json={"login": "CCimen"}).status_code, 403)
        self.fixture.login("maintainer@example.com")
        self.assertEqual(self.client.post(f"{path}/5001/revoke").status_code, 204)
        self.assertEqual(self.client.get(path).json()["items"], [])
        with helper.runtime.transaction() as connection:
            events = connection.execute("""SELECT action FROM review_agent.admin_audit_events
                WHERE action LIKE 'review_requester_%' ORDER BY id""").fetchall()
        self.assertEqual(events, [("review_requester_granted",), ("review_requester_revoked",)])

    def test_repository_scope_covers_lists_totals_and_direct_history(self) -> None:
        team = self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Onboard"}
        ).json()
        user = self.client.post(
            "/api/users",
            json={"email": "reader@example.com", "password": test_admin_api.PASSWORD},
        ).json()
        self.client.put(
            f"/api/teams/{team['id']}/members",
            json={
                "email": user["email"],
                "role": "viewer",
                "reason": "Review visibility",
            },
        )
        helper = test_postgres_reporting_cli.PostgreSQLOperatorReportingTests("runTest")
        helper.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        helper.runtime.open()
        self.addCleanup(helper.runtime.close)
        runs = []
        for index, repository in enumerate(("example/payments", "example/private")):
            helper.repository = repository
            helper.provider_repository_id = 930 + index
            helper.register_repository()
            runs.append(helper.start(pr_number=1, request_suffix=f"scope-{index}"))
        with helper.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.team_repositories (repository_id, team_id, assigned_by) SELECT id, %s, %s FROM review_agent.repositories WHERE full_name = 'example/payments'",
                (team["id"], user["id"]),
            )
        self.fixture.login("reader@example.com")
        repositories = self.client.get("/api/repositories").json()
        self.assertEqual(
            [item["repository"] for item in repositories["items"]], ["example/payments"]
        )
        self.assertEqual(repositories["total"], 1)
        self.assertEqual(repositories["totals"]["active_requests"], 1)
        for path in ("/api/history", "/api/pull-requests"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["total"], 1)
            self.assertEqual(len(response.json()["items"]), 1)
            self.assertEqual(
                self.client.get(f"{path}?repository=example/private").json()["items"],
                [],
            )
        overview = self.client.get("/api/overview").json()
        self.assertEqual(overview["repository_count"], 1)
        self.assertEqual(overview["active_requests"], 1)
        self.assertEqual(overview["lifetime"]["requests"], 1)
        self.assertIsNone(overview["review_capacity"])
        self.assertEqual(
            self.client.get(f"/api/history/{runs[0].run.id}").status_code, 200
        )
        self.assertEqual(
            self.client.get(f"/api/history/{runs[1].run.id}").status_code, 404
        )

    def test_team_membership_requires_maintainer_and_revocation_is_immediate(
        self,
    ) -> None:
        response = self.client.post(
            "/api/teams",
            json={
                "name": "Payments",
                "description": "Payment services",
                "reason": "Onboard the team",
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        team_id = response.json()["id"]
        users = []
        for email in ("maintainer@example.com", "reader@example.com"):
            response = self.client.post(
                "/api/users",
                json={"email": email, "password": test_admin_api.PASSWORD},
            )
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()["role"], "member")
            users.append(response.json()["id"])
        response = self.client.put(
            f"/api/teams/{team_id}/members",
            json={
                "email": "maintainer@example.com",
                "role": "maintainer",
                "reason": "Team owner",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

        self.fixture.login("maintainer@example.com")
        teams = self.client.get("/api/teams").json()["items"]
        self.assertEqual(
            [(item["id"], item["role"]) for item in teams], [(team_id, "maintainer")]
        )
        self.assertEqual(self.client.get("/api/users").status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/teams", json={"name": "Other", "reason": "Try creation"}
            ).status_code,
            403,
        )
        response = self.client.put(
            f"/api/teams/{team_id}/members",
            json={
                "email": "reader@example.com",
                "role": "viewer",
                "reason": "Review visibility",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

        self.fixture.login("reader@example.com")
        self.assertEqual(
            self.client.get(f"/api/teams/{team_id}").json()["role"], "viewer"
        )
        access_revision = self.client.get("/api/me").json()["access_revision"]
        self.assertEqual(
            self.client.put(
                f"/api/teams/{team_id}/members",
                json={
                    "email": "reader@example.com",
                    "role": "maintainer",
                    "reason": "Attempt escalation",
                },
            ).status_code,
            403,
        )
        reader_cookie = self.client.cookies.get("__Host-review_agent_session")
        self.fixture.login("maintainer@example.com")
        response = self.client.post(
            f"/api/teams/{team_id}/members/{users[1]}/remove",
            json={"reason": "Access no longer needed"},
        )
        self.assertEqual(response.status_code, 204, response.text)
        headers = {"Cookie": f"__Host-review_agent_session={reader_cookie}"}
        self.assertEqual(
            self.client.get(f"/api/teams/{team_id}", headers=headers).status_code, 404
        )
        self.assertEqual(
            self.client.get(
                f"/api/overview?team_id={team_id}", headers=headers
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/api/teams", headers=headers).json()["items"], []
        )
        self.assertGreater(
            self.client.get("/api/me", headers=headers).json()["access_revision"],
            access_revision,
        )

    def test_quality_scope_and_maintainer_decisions_use_current_membership(
        self,
    ) -> None:
        from review_agent.review import decisions

        team = self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Onboard"}
        ).json()
        user = self.client.post(
            "/api/users",
            json={"email": "reader@example.com", "password": test_admin_api.PASSWORD},
        ).json()
        owner_cookie = self.client.cookies.get("__Host-review_agent_session")
        owner_headers = {"Cookie": f"__Host-review_agent_session={owner_cookie}"}
        self.client.put(
            f"/api/teams/{team['id']}/members",
            json={
                "email": user["email"],
                "role": "viewer",
                "reason": "Review visibility",
            },
        )
        helper = test_postgres_reporting_cli.PostgreSQLOperatorReportingTests("runTest")
        helper.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        helper.runtime.open()
        self.addCleanup(helper.runtime.close)
        batches = []
        runs = []
        feedback = []
        for index, repository in enumerate(("example/payments", "example/private")):
            helper.repository = repository
            helper.provider_repository_id = 930 + index
            helper.register_repository()
            run = helper.start(pr_number=1, request_suffix=f"quality-scope-{index}")
            batch = helper.record_finding(run)
            publication = helper.publish_run(run, batch, key_character=str(index))
            with helper.runtime.transaction() as connection:
                feedback.append(
                    connection.execute(
                        "INSERT INTO review_agent.review_quality_feedback (pull_request_id, publication_id, category, reason, actor_user_id, created_at) VALUES (%s, %s, 'missed_issue', 'A retained miss', '1', statement_timestamp()) RETURNING id",
                        (run.run.pull_request_id, publication.id),
                    ).fetchone()[0]
                )
            batches.append(batch)
            runs.append(run)
        with helper.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.team_repositories (repository_id, team_id, assigned_by) SELECT id, %s, %s FROM review_agent.repositories WHERE full_name = 'example/payments'",
                (team["id"], user["id"]),
            )
        self.fixture.login("reader@example.com")
        report = self.client.get("/api/quality")
        self.assertEqual(report.status_code, 200, report.text)
        self.assertEqual(report.json()["completed_reviews"], 1)
        window = {"start": "2000-01-01T00:00:00Z", "end": "2000-01-02T00:00:00Z"}
        historical = self.client.get("/api/quality", params=window)
        self.assertEqual(historical.status_code, 200, historical.text)
        self.assertEqual(historical.json()["completed_reviews"], 0)
        self.assertEqual(
            self.client.get("/api/quality", params={"start": window["start"]}).status_code,
            422,
        )
        self.assertEqual(report.json()["published_findings"], 1)
        self.assertEqual(report.json()["triage_backlog"], 1)
        self.assertEqual(
            [item["repository"] for item in report.json()["cohorts"]],
            ["example/payments"],
        )
        self.assertEqual(
            [
                item["id"]
                for item in self.client.get("/api/quality/feedback").json()["items"]
            ],
            [feedback[0]],
        )
        for index, expected in enumerate((200, 404)):
            item = batches[index].items[0]
            self.assertEqual(
                self.client.get(
                    f"/api/history/{runs[index].run.id}/findings"
                ).status_code,
                expected,
            )
            self.assertEqual(
                self.client.get(
                    f"/api/findings/{item.fingerprint}",
                    params={
                        "repository": "example/payments"
                        if index == 0
                        else "example/private",
                        "occurrence_id": int(item.occurrence_id),
                    },
                ).status_code,
                expected,
            )
        item = batches[0].items[0]
        helper.repository = "example/payments"
        helper.provider_repository_id = 930
        draft = helper.record_finding(
            helper.start(pr_number=2, request_suffix="unpublished-quality")
        ).items[0]
        self.assertEqual(draft.fingerprint, item.fingerprint)
        decisions.decide_finding(
            helper.runtime,
            decisions.DecisionRequest(
                repository=helper.repository, fingerprint=draft.fingerprint,
                occurrence_id=draft.occurrence_id, decision="resolved", actor="operator",
                reason="Decision on the unpublished occurrence",
            ),
        )
        detail_path = f"/api/findings/{item.fingerprint}"
        detail = self.client.get(detail_path, params={"repository": helper.repository}).json()
        self.assertEqual(detail["finding"]["occurrence_id"], item.occurrence_id)
        self.assertEqual(detail["finding"]["occurrence_count"], 1)
        self.assertIsNone(detail["finding"]["latest_decision"])
        self.assertEqual(detail["decisions"], [])
        hidden = self.client.get(
            detail_path, params={"repository": helper.repository, "occurrence_id": draft.occurrence_id}
        )
        missing = self.client.get(f"/api/findings/{'f' * 64}", params={"repository": helper.repository})
        self.assertEqual((hidden.status_code, missing.status_code), (404, 404))
        self.assertEqual(hidden.json(), missing.json())
        url = f"/api/findings/{item.fingerprint}/decisions"
        decision = {
            "repository": "example/payments",
            "occurrence_id": int(item.occurrence_id),
            "decision": "false_positive",
            "reason": "The guard covers this context",
            "expires_days": 30,
        }
        self.assertEqual(self.client.post(url, json=decision).status_code, 403)
        self.assertEqual(
            self.client.post(
                f"/api/quality/feedback/{feedback[0]}/triage",
                json={"status": "insufficient", "reason": "Needs a reproduction"},
            ).status_code,
            403,
        )
        promoted = self.client.put(
            f"/api/teams/{team['id']}/members",
            json={
                "email": user["email"],
                "role": "maintainer",
                "reason": "Team review responsibility",
            },
            headers=owner_headers,
        )
        self.assertEqual(promoted.status_code, 200, promoted.text)
        hidden_decision = self.client.post(url, json={**decision, "occurrence_id": draft.occurrence_id})
        self.assertEqual(hidden_decision.status_code, 404)
        self.assertEqual(hidden_decision.json(), missing.json())
        result = self.client.post(url, json=decision)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["actor"], f"team-maintainer:{user['id']}")
        decided_at = datetime.fromisoformat(result.json()["created_at"])
        later = helper.start(pr_number=3, request_suffix="changed-context")
        changed = helper.record_finding(later, context_hash="d" * 40)
        helper.publish_run(later, changed, key_character="3")
        with helper.runtime.transaction() as connection:
            changed_at = connection.execute(
                "SELECT observed_at FROM review_agent.finding_occurrences WHERE id = %s",
                (changed.items[0].occurrence_id,),
            ).fetchone()[0]
        for end, expected in (
            (decided_at, (0, 0)),
            (changed_at, (1, 0)),
            (changed_at + timedelta(days=2), (0, 1)),
            (datetime.fromisoformat(result.json()["expires_at"]), (0, 0)),
        ):
            with self.subTest(end=end):
                snapshot = self.client.get(
                    "/api/quality",
                    params={
                        "start": (end - timedelta(days=1)).isoformat(),
                        "end": end.isoformat(),
                    },
                )
                self.assertEqual(snapshot.status_code, 200, snapshot.text)
                totals = snapshot.json()
                self.assertEqual(
                    (
                        totals["active_suppressions"],
                        totals["suppressions_invalidated_by_context"],
                    ),
                    expected,
                )
        foreign = batches[1].items[0]
        self.assertEqual(
            self.client.post(
                f"/api/findings/{foreign.fingerprint}/decisions",
                json={
                    **decision,
                    "repository": "example/private",
                    "occurrence_id": int(foreign.occurrence_id),
                },
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/quality/feedback/{feedback[1]}/triage",
                json={"status": "insufficient", "reason": "Needs a reproduction"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/api/quality/feedback/{feedback[0]}/triage",
                json={"status": "insufficient", "reason": "Needs a reproduction"},
            ).status_code,
            200,
        )

    def test_owner_hierarchy_protects_privileged_accounts_and_last_owner(self) -> None:
        owner = self.client.get("/api/me").json()
        self.assertEqual(owner["role"], "owner")
        admin = self.client.post(
            "/api/users",
            json={
                "email": "admin2@example.com",
                "password": test_admin_api.PASSWORD,
                "role": "admin",
            },
        ).json()
        self.fixture.login("admin2@example.com")
        for target in (owner, admin):
            response = self.client.patch(
                f"/api/users/{target['id']}",
                json={"password": "replacement-test-password"},
            )
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            self.client.post(
                "/api/users",
                json={
                    "email": "escalated@example.com",
                    "password": test_admin_api.PASSWORD,
                    "role": "owner",
                },
            ).status_code,
            403,
        )
        member = self.client.post(
            "/api/users",
            json={"email": "member@example.com", "password": test_admin_api.PASSWORD},
        ).json()
        self.assertEqual(member["role"], "member")
        self.assertEqual(
            self.client.patch(
                f"/api/users/{member['id']}", json={"role": "admin"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/users/{member['id']}", json={"active": False}
            ).status_code,
            200,
        )
        self.fixture.login()
        self.assertEqual(
            self.client.patch(
                f"/api/users/{owner['id']}", json={"role": "admin"}
            ).status_code,
            409,
        )
        promoted = self.client.patch(
            f"/api/users/{admin['id']}", json={"role": "owner"}
        )
        self.assertEqual(promoted.status_code, 200, promoted.text)
        self.assertEqual(
            self.client.patch(
                f"/api/users/{owner['id']}", json={"role": "admin"}
            ).status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/me").status_code, 401)

    def test_audit_visibility_follows_the_target_and_preserves_actor(self) -> None:
        owner = self.client.get("/api/me").json()
        admin = self.client.post(
            "/api/users",
            json={
                "email": "admin2@example.com",
                "password": test_admin_api.PASSWORD,
                "role": "admin",
            },
        ).json()
        team = self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Onboard payment reviews"}
        ).json()
        self.fixture.login("admin2@example.com")
        member = self.client.post(
            "/api/users",
            json={"email": "member@example.com", "password": test_admin_api.PASSWORD},
        ).json()
        self.fixture.authorize_audit()
        result = self.client.get("/api/audit")
        self.assertEqual(result.status_code, 200, result.text)
        events = result.json()["items"]
        self.assertTrue(events)
        self.assertTrue(all(not event["owner_only"] for event in events))
        self.assertTrue(
            any(
                event["action"] == "team_created"
                and event["actor_id"] == owner["id"]
                and event["team_id"] == team["id"]
                for event in events
            )
        )
        self.assertTrue(
            any(
                event["subject"] == member["id"] and event["actor_id"] == admin["id"]
                for event in events
            )
        )
        self.assertFalse(
            any(event["subject"] in (owner["id"], admin["id"]) for event in events)
        )
        self.fixture.login()
        self.fixture.authorize_audit()
        own = self.client.get("/api/audit?limit=1").json()
        self.assertIsNotNone(own["next_before_id"])
        older = self.client.get(f"/api/audit?before_id={own['next_before_id']}").json()
        self.assertNotIn(
            own["items"][0]["id"], [event["id"] for event in older["items"]]
        )
        self.assertTrue(any(event["owner_only"] for event in older["items"]))
        self.assertNotIn(test_admin_api.PASSWORD, self.client.get("/api/audit").text)
        self.fixture.login("member@example.com")
        self.assertEqual(self.client.get("/api/audit").status_code, 403)
        self.assertEqual(
            self.client.get(f"/api/teams/{team['id']}/events").status_code, 403
        )

    def test_audit_search_and_exports_share_filters_and_preserve_values(self) -> None:
        import csv
        import io
        import json
        from datetime import datetime, timedelta, timezone

        owner = self.client.get("/api/me").json()
        start = datetime.now(timezone.utc) - timedelta(seconds=1)
        selected = self.client.post(
            "/api/teams", json={"name": "Invoices", "reason": "=invoice approval"}
        ).json()
        self.client.post("/api/teams", json={"name": "Other", "reason": "Other work"})
        filters = {
            "search": "invoice",
            "action": "team_created",
            "actor_id": owner["id"],
        }
        self.fixture.authorize_audit()
        response = self.client.get("/api/audit", params=filters)
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["team_id"], selected["id"])
        self.assertEqual(items[0]["reason"], "=invoice approval")
        for extra in ({"outcome": "failed"}, {"until": start.isoformat()}):
            self.assertEqual(
                self.client.get("/api/audit", params={**filters, **extra}).json()[
                    "items"
                ],
                [],
            )
        self.assertEqual(
            self.client.get(
                "/api/audit", params={"since": "2026-09-01T00:00:00"}
            ).status_code,
            422,
        )
        self.assertEqual(
            self.client.get(
                "/api/audit",
                params={
                    "since": "2026-09-02T00:00:00Z",
                    "until": "2026-09-01T00:00:00Z",
                },
            ).status_code,
            422,
        )
        for format in ("json", "csv", "jsonl", "otlp"):
            with self.subTest(format=format):
                export = self.client.get(
                    "/api/audit/export", params={**filters, "format": format}
                )
                self.assertEqual(export.status_code, 200, export.text)
                self.assertEqual(export.headers["x-audit-count"], "1")
                self.assertIn("attachment;", export.headers["content-disposition"])
                self.assertEqual(export.headers["cache-control"], "no-store")
                if format == "json":
                    self.assertEqual(export.json()["items"], items)
                elif format == "jsonl":
                    self.assertEqual(
                        [json.loads(line) for line in export.text.splitlines()], items
                    )
                elif format == "csv":
                    rows = list(csv.DictReader(io.StringIO(export.text)))
                    self.assertEqual(rows[0]["reason"], "'=invoice approval")
                    self.assertEqual(rows[0]["actor_id"], owner["id"])
                else:
                    resource = export.json()["resourceLogs"][0]
                    records = resource["scopeLogs"][0]["logRecords"]
                    self.assertEqual(len(records), 1)
                    self.assertEqual(
                        records[0]["body"]["stringValue"], "=invoice approval"
                    )
                    self.assertIsInstance(records[0]["timeUnixNano"], str)
                    self.assertEqual(records[0]["severityNumber"], 9)
                    self.assertNotIn("traceId", records[0])
                    attributes = {
                        item["key"]: item["value"] for item in records[0]["attributes"]
                    }
                    self.assertEqual(
                        attributes["review_agent.audit.event_id"],
                        {"intValue": str(items[0]["id"])},
                    )
        page = self.client.get(
            "/api/audit/export",
            params={"format": "json", "action": "team_created", "limit": 1},
        )
        self.assertEqual(page.status_code, 200, page.text)
        next_id = page.headers["x-audit-next-before-id"]
        older = self.client.get(
            "/api/audit/export",
            params={
                "format": "json",
                "action": "team_created",
                "limit": 1,
                "before_id": next_id,
            },
        )
        self.assertNotEqual(
            page.json()["items"][0]["id"], older.json()["items"][0]["id"]
        )
        self.assertEqual(
            self.client.get("/api/audit/export?format=json&limit=1001").status_code, 422
        )

    def test_audit_access_requires_justification_and_records_reads_and_exports(
        self,
    ) -> None:
        owner = self.client.get("/api/me").json()
        team = self.client.post(
            "/api/teams", json={"name": "Audit access", "reason": "Onboard"}
        ).json()
        for path in (
            "/api/audit",
            "/api/audit/export",
            f"/api/teams/{team['id']}/events",
        ):
            self.assertEqual(self.client.get(path).status_code, 403, path)
        self.assertEqual(
            self.client.post(
                "/api/audit/access",
                json={"purpose": "access_review", "reason": "short"},
            ).status_code,
            422,
        )
        reason = "Investigate an unexpected repository access change"
        response = self.client.post(
            "/api/audit/access", json={"purpose": "access_review", "reason": reason}
        )
        self.assertEqual(response.status_code, 201, response.text)
        grant = response.json()
        headers = {"X-Audit-Access-ID": grant["id"]}
        result = self.client.get("/api/audit?action=team_created", headers=headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(result.json()["items"]), 1)
        result = self.client.get(
            "/api/audit/export?format=json&action=team_created", headers=headers
        )
        self.assertEqual(result.status_code, 200, result.text)
        with psycopg.connect(DSN) as connection:
            rows = connection.execute(
                "SELECT action, actor_id, reason, details, owner_only FROM review_agent.admin_audit_events WHERE operation_id = %s ORDER BY id",
                (grant["id"],),
            ).fetchall()
        self.assertEqual(
            [row[0] for row in rows],
            ["audit_access_started", "audit_viewed", "audit_exported"],
        )
        for row in rows:
            self.assertEqual(str(row[1]), owner["id"])
            self.assertEqual(row[2], reason)
            self.assertEqual(row[3]["purpose"], "access_review")
            self.assertTrue(row[4])
        self.assertEqual(rows[-1][3]["format"], "json")
        self.assertEqual(rows[-1][3]["returned_count"], 1)
        self.assertEqual(rows[-1][3]["action"], "team_created")
        self.assertEqual(
            self.client.post(f"/api/audit/access/{grant['id']}/end").status_code, 204
        )
        self.assertEqual(
            self.client.get("/api/audit", headers=headers).status_code, 403
        )

    def test_audit_access_is_bound_to_actor_scope_expiry_and_current_permissions(
        self,
    ) -> None:
        owner = self.client.get("/api/me").json()
        team = self.client.post(
            "/api/teams", json={"name": "Audit scope", "reason": "Onboard"}
        ).json()
        self.client.post(
            "/api/users",
            json={
                "email": "audit-admin@example.com",
                "password": test_admin_api.PASSWORD,
                "role": "admin",
            },
        )
        reason = {
            "purpose": "incident_investigation",
            "reason": "Investigate unexpected configuration changes",
        }
        grant = self.client.post(
            f"/api/audit/access?team_id={team['id']}", json=reason
        ).json()
        headers = {"X-Audit-Access-ID": grant["id"]}
        path = f"/api/teams/{team['id']}/events"
        self.assertEqual(self.client.get(path, headers=headers).status_code, 200)
        self.assertEqual(
            self.client.get("/api/audit", headers=headers).status_code, 403
        )
        self.assertEqual(
            self.client.get("/api/audit/export", headers=headers).status_code, 403
        )
        self.fixture.login("audit-admin@example.com")
        self.assertEqual(self.client.get(path, headers=headers).status_code, 403)
        self.fixture.login()
        changed = self.client.patch(
            f"/api/users/{owner['id']}",
            json={"active": True, "reason": "Reconfirm owner account access"},
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(
            changed.json()["access_revision"], owner["access_revision"] + 1
        )
        self.fixture.login()
        self.assertEqual(self.client.get(path, headers=headers).status_code, 403)
        grant = self.client.post("/api/audit/access", json=reason).json()
        headers = {"X-Audit-Access-ID": grant["id"]}
        with psycopg.connect(DSN) as connection:
            connection.execute(
                "UPDATE review_agent.admin_audit_events SET recorded_at = now() - interval '31 minutes' WHERE operation_id = %s",
                (grant["id"],),
            )
        self.assertEqual(
            self.client.get("/api/audit/export", headers=headers).status_code, 403
        )

    def test_audit_exports_enforce_role_and_event_audience(self) -> None:
        self.client.post(
            "/api/users",
            json={
                "email": "admin2@example.com",
                "password": test_admin_api.PASSWORD,
                "role": "admin",
            },
        )
        self.client.post(
            "/api/users",
            json={"email": "member@example.com", "password": test_admin_api.PASSWORD},
        )
        self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Team access"}
        )
        self.fixture.login("admin2@example.com")
        self.fixture.authorize_audit()
        result = self.client.get("/api/audit/export?format=json")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["items"])
        self.assertTrue(
            all(not event["owner_only"] for event in result.json()["items"])
        )
        self.fixture.login("member@example.com")
        self.assertEqual(
            self.client.get("/api/audit/export?format=otlp").status_code, 403
        )

    def test_repository_approval_is_atomic_idempotent_and_requires_platform_admin(
        self,
    ) -> None:
        from unittest.mock import Mock, patch
        from review_agent.github import app_auth, app_inventory
        from review_agent.postgres import github_app

        team = self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Onboard"}
        ).json()
        other = self.client.post(
            "/api/teams", json={"name": "Other", "reason": "Onboard"}
        ).json()
        self.client.post(
            "/api/users",
            json={
                "email": "maintainer@example.com",
                "password": test_admin_api.PASSWORD,
            },
        )
        self.client.put(
            f"/api/teams/{team['id']}/members",
            json={
                "email": "maintainer@example.com",
                "role": "maintainer",
                "reason": "Team owner",
            },
        )
        self.fixture.login("maintainer@example.com")
        body = {
            "repository": "https://github.com/example/payments",
            "reason": "Review payment changes",
        }
        response = self.client.post(
            f"/api/teams/{team['id']}/repository-requests", json=body
        )
        self.assertEqual(response.status_code, 201, response.text)
        request = response.json()
        self.assertEqual(request["repository_name"], "example/payments")
        self.assertEqual(
            self.client.post(
                f"/api/teams/{team['id']}/repository-requests", json=body
            ).json()["id"],
            request["id"],
        )
        self.assertEqual(
            self.client.post(
                f"/api/repository-requests/{request['id']}/approve",
                json={"reason": "Self approval"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/repository-requests/{request['id']}/reject",
                json={"reason": "Self rejection"},
            ).status_code,
            403,
        )
        inventory = app_inventory.RepositoryInventory(
            app_inventory.InstallationMetadata(
                github_app.InstallationDefinition(
                    provider_installation_id=7001,
                    account_id=8001,
                    account_login="example",
                    account_type=github_app.AccountType.ORGANIZATION,
                    repository_selection=github_app.RepositorySelection.SELECTED,
                    contents_permission=github_app.PermissionLevel.READ,
                    issues_permission=github_app.PermissionLevel.WRITE,
                    pull_requests_permission=github_app.PermissionLevel.WRITE,
                ),
                github_app.InstallationStatus.ACTIVE,
            ),
            github_app.InstallationRepositoryDefinition(9001, "example/payments"),
        )
        self.fixture.login()
        url = f"/api/repository-requests/{request['id']}/approve"
        with (
            patch("review_agent.operations.readiness.github_app_authenticator", side_effect=ValueError),
            patch("review_agent.console.application.approve_repository_request") as approve,
        ):
            refusal = self.client.post(url, json={"reason": "Missing credentials"})
            self.assertEqual(refusal.status_code, 503)
            self.assertEqual(refusal.headers.get("Review-Agent-Write-Status"), "not-started")
            approve.assert_not_called()
        with patch("review_agent.operations.readiness.github_app_authenticator") as factory:
            for failure, status in (
                (app_auth.GitHubAppTokenRetryable("timeout"), 503),
                (app_auth.GitHubAppTokenPermanent("denied"), 502),
            ):
                with self.subTest(failure=type(failure).__name__):
                    factory.return_value.app_json.side_effect = failure
                    refusal = self.client.post(url, json={"reason": "Verify access"})
                    self.assertEqual(refusal.status_code, status)
                    self.assertEqual(refusal.headers.get("Review-Agent-Write-Status"), "not-started")
        with (
            patch(
                "review_agent.operations.readiness.github_app_authenticator",
                return_value=Mock(),
            ),
            patch.object(
                app_inventory, "read_repository_inventory", return_value=inventory
            ) as verify,
        ):
            approved = self.client.post(
                url,
                json={
                    "reason": "Ownership and grant checked",
                    "profile": "default-standard",
                },
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["status"], "approved")
            self.assertEqual(
                self.client.post(url, json={"reason": "Retry after disconnect"}).json(),
                approved.json(),
            )
            verify.assert_called_once()
            repos = self.client.get(f"/api/teams/{team['id']}/repositories").json()[
                "items"
            ]
            self.assertEqual(
                [(repo["repository"], repo["enabled"]) for repo in repos],
                [("example/payments", True)],
            )
            competing = self.client.post(
                f"/api/teams/{other['id']}/repository-requests", json=body
            ).json()
            conflict = self.client.post(
                f"/api/repository-requests/{competing['id']}/approve",
                json={"reason": "Competing ownership", "profile": "other-profile"},
            )
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(
                self.client.get(f"/api/teams/{team['id']}/repositories").json()[
                    "items"
                ][0]["profile"],
                "default-standard",
            )
            self.assertEqual(
                self.client.get(f"/api/teams/{other['id']}/repositories").json()[
                    "items"
                ],
                [],
            )
            self.assertEqual(
                self.client.get("/api/repository-requests?status=pending").json()[
                    "pending"
                ],
                1,
            )
        self.fixture.authorize_audit(team["id"])
        events = self.client.get(f"/api/teams/{team['id']}/events").json()["items"]
        self.assertEqual(
            sum(event["action"] == "request_approved" for event in events), 1
        )
        with psycopg.connect(DSN) as connection, connection.transaction():
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.github_app_repository_access_events WHERE event_kind = 'enabled'"
                ).fetchone()[0],
                1,
            )

    def test_approval_preserves_a_grant_revoked_during_provider_verification(
        self,
    ) -> None:
        from unittest.mock import Mock, patch
        from review_agent.github import app_inventory
        from review_agent.postgres import github_app

        team = self.client.post(
            "/api/teams", json={"name": "Payments", "reason": "Onboard"}
        ).json()
        request = self.client.post(
            f"/api/teams/{team['id']}/repository-requests",
            json={"repository": "example/payments", "reason": "Review changes"},
        ).json()
        definition = github_app.InstallationDefinition(
            provider_installation_id=7001,
            account_id=8001,
            account_login="example",
            account_type=github_app.AccountType.ORGANIZATION,
            repository_selection=github_app.RepositorySelection.SELECTED,
            contents_permission=github_app.PermissionLevel.READ,
            issues_permission=github_app.PermissionLevel.WRITE,
            pull_requests_permission=github_app.PermissionLevel.WRITE,
        )
        inventory = app_inventory.RepositoryInventory(
            app_inventory.InstallationMetadata(
                definition, github_app.InstallationStatus.ACTIVE
            ),
            github_app.InstallationRepositoryDefinition(9001, "example/payments"),
        )
        with psycopg.connect(DSN) as connection, connection.transaction():
            installation = github_app.sync_installation(connection, definition)
            granted = github_app.grant_repository_access(
                connection,
                installation_id=installation.id,
                provider_repository_id=9001,
                full_name="example/payments",
                actor="test:bootstrap",
                reason="Existing grant",
            )

        def revoked_during_verification(*args, **kwargs):
            with psycopg.connect(DSN) as connection, connection.transaction():
                github_app.remove_repository_access(
                    connection,
                    repository_id=granted.repository_id,
                    actor="webhook:removal",
                    reason="GitHub removed the grant",
                )
            return inventory

        with (
            patch(
                "review_agent.operations.readiness.github_app_authenticator",
                return_value=Mock(),
            ),
            patch.object(
                app_inventory,
                "read_repository_inventory",
                side_effect=revoked_during_verification,
            ),
        ):
            response = self.client.post(
                f"/api/repository-requests/{request['id']}/approve",
                json={"reason": "Verify and enable"},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            self.client.get(f"/api/teams/{team['id']}/repositories").json()["items"], []
        )
        self.assertEqual(
            self.client.get("/api/repository-requests?status=pending").json()[
                "pending"
            ],
            1,
        )
        with psycopg.connect(DSN) as connection, connection.transaction():
            current = github_app.get_repository_access(
                connection, granted.repository_id
            )
        self.assertFalse(current.enabled)
        self.assertEqual(current.access_state, github_app.RepositoryAccess.REMOVED)

    def test_maintainer_run_actions_are_scoped_and_use_the_authenticated_actor(
        self,
    ) -> None:
        from tests import test_admin_run_actions

        owner_cookie = self.client.cookies.get("__Host-review_agent_session")
        owner_headers = {"Cookie": f"__Host-review_agent_session={owner_cookie}"}
        team = self.client.post(
            "/api/teams",
            json={"name": "Review operations", "reason": "Own review work"},
        ).json()
        user = self.client.post(
            "/api/users",
            json={
                "email": "maintainer@example.com",
                "password": test_admin_api.PASSWORD,
            },
        ).json()
        self.client.put(
            f"/api/teams/{team['id']}/members",
            json={
                "email": user["email"],
                "role": "viewer",
                "reason": "Initial read access",
            },
        )
        helper = test_admin_run_actions.AdminRunActionTests("runTest")
        helper.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        helper.runtime.open()
        self.addCleanup(helper.runtime.close)
        own, foreign = (helper.queued_job(suffix=index) for index in (1, 2))
        with helper.runtime.transaction() as connection:
            repository_id = connection.execute(
                "SELECT pr.repository_id FROM review_agent.pull_requests pr JOIN review_agent.review_runs run ON run.pull_request_id = pr.id WHERE run.id = %s",
                (own.review_run_id,),
            ).fetchone()[0]
        self.assertEqual(
            self.client.put(
                f"/api/repository-ownership/{repository_id}",
                json={
                    "team_id": team["id"],
                    "expected_team_id": None,
                    "reason": "Team responsibility",
                },
            ).status_code,
            204,
        )
        self.fixture.login(user["email"])
        self.assertFalse(
            self.client.get(f"/api/history/{own.review_run_id}").json()["can_maintain"]
        )
        self.assertEqual(
            self.client.get(f"/api/history/{own.review_run_id}/controls").status_code,
            403,
        )
        self.client.put(
            f"/api/teams/{team['id']}/members",
            json={
                "email": user["email"],
                "role": "maintainer",
                "reason": "Review responsibility",
            },
            headers=owner_headers,
        )
        self.assertTrue(
            self.client.get(f"/api/history/{own.review_run_id}").json()["can_maintain"]
        )
        controls = self.client.get(f"/api/history/{own.review_run_id}/controls")
        self.assertEqual(controls.status_code, 200, controls.text)
        self.assertFalse(controls.json()["actions"]["mark_stalled"]["available"])
        self.assertEqual(
            self.client.get(
                f"/api/history/{foreign.review_run_id}/controls"
            ).status_code,
            404,
        )
        for job, expected in ((foreign, 404), (own, 200)):
            response = self.client.post(
                f"/api/history/{job.review_run_id}/actions",
                json={
                    "action": "cancel",
                    "expected_job_id": int(job.id),
                    "expected_lease_generation": job.lease_generation,
                    "expected_status": job.status.value,
                    "expected_available_at": job.available_at.isoformat(),
                    "reason": "No longer needed",
                },
            )
            self.assertEqual(response.status_code, expected, response.text)
        self.assertEqual(
            self.client.get(f"/api/teams/{team['id']}/events").status_code, 403
        )
        self.fixture.login()
        self.fixture.authorize_audit(team["id"])
        events = self.client.get(f"/api/teams/{team['id']}/events").json()["items"]
        action = next(event for event in events if event["action"] == "run_action")
        self.assertEqual(action["actor_id"], user["id"])
        self.assertEqual(action["actor_email"], user["email"])
        self.assertEqual(action["actor_role"], "team-maintainer")

        admin = self.client.post(
            "/api/users",
            json={"email": "recovery@example.com", "password": test_admin_api.PASSWORD, "role": "admin"},
        ).json()
        with helper.runtime.transaction() as connection:
            recovered_repository = connection.execute(
                "UPDATE review_agent.review_runs AS run "
                "SET started_at = statement_timestamp() - interval '31 minutes', "
                "last_heartbeat_at = statement_timestamp() - interval '30 minutes' "
                "FROM review_agent.pull_requests pr WHERE run.id = %s AND pr.id = run.pull_request_id "
                "RETURNING pr.repository_id",
                (foreign.review_run_id,),
            ).fetchone()[0]
        assigned = self.client.put(
            f"/api/repository-ownership/{recovered_repository}",
            json={"team_id": team["id"], "expected_team_id": None, "reason": "Investigate the run"},
        )
        self.assertEqual(assigned.status_code, 204)
        self.fixture.login(admin["email"])
        path = f"/api/history/{foreign.review_run_id}"
        reason = "Investigated an interrupted deployment"
        recovered = self.client.post(
            f"{path}/actions",
            json={
                "action": "mark_stalled", "reason": reason,
                "expected_job_id": foreign.id, "expected_lease_generation": foreign.lease_generation,
                "expected_status": foreign.status.value, "expected_available_at": foreign.available_at.isoformat(),
            },
        )
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["audit"], [])
        self.assertEqual(self.client.get(f"{path}/controls").json()["audit"], [])
        self.fixture.login(user["email"])
        self.assertEqual(self.client.get(f"{path}/controls").json()["audit"], [])
        visible = self.client.get(f"/api/history/{own.review_run_id}/controls").json()["audit"]
        self.assertEqual([event["reason"] for event in visible], ["No longer needed"])
        self.fixture.login()
        self.assertEqual(self.client.get(f"{path}/controls").json()["audit"][0]["reason"], reason)

    def test_console_pool_can_serve_concurrent_page_queries(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from review_agent.postgres.runtime import PostgreSQLRuntimeRole

        runtime = PostgreSQLRuntime(
            PostgresDatabaseUrl(DSN), role=PostgreSQLRuntimeRole.OPERATOR
        )
        runtime.open()
        self.addCleanup(runtime.close)
        started = Barrier(4, timeout=2)

        def query() -> int:
            with runtime.transaction() as connection:
                started.wait()
                return connection.execute(
                    "SELECT count(*) FROM review_agent.teams"
                ).fetchone()[0]

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: query(), range(4)))
        self.assertEqual(results, [0, 0, 0, 0])
        self.assertLessEqual(runtime.pool_metrics().maximum_size, 4)

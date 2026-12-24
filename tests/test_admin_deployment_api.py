from __future__ import annotations

import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from review_agent.console.api.deployment import (  # noqa: E402
    DokployDeployment,
    DokployError,
    create_router,
)


class AdminDeploymentTests(unittest.TestCase):
    def test_reads_only_the_configured_application_and_returns_safe_fields(
        self,
    ) -> None:
        opener = Mock()
        opener.open.side_effect = [
            io.BytesIO(
                json.dumps(
                    {
                        "appName": "reviews",
                        "composeType": "docker-compose",
                        "serverId": None,
                        "env": "private",
                    }
                ).encode()
            ),
            io.BytesIO(
                json.dumps(
                    [
                        {
                            "containerId": "abc123",
                            "name": "reviews-worker-1",
                            "state": "running",
                            "status": "Up 1 hour",
                            "env": "private",
                        }
                    ]
                ).encode()
            ),
        ]
        with patch("urllib.request.build_opener", return_value=opener):
            result = DokployDeployment(
                "https://deploy.example.test", "test-key", "approved-compose"
            ).status()
        self.assertEqual(result.containers[0].service, "worker-1")
        self.assertNotIn("private", result.model_dump_json())
        first, second = [call.args[0] for call in opener.open.call_args_list]
        self.assertEqual(
            first.full_url,
            "https://deploy.example.test/api/compose.one?composeId=approved-compose",
        )
        self.assertEqual(
            second.full_url,
            "https://deploy.example.test/api/docker.getContainersByAppNameMatch?appName=reviews&appType=docker-compose",
        )
        self.assertEqual(first.get_header("X-api-key"), "test-key")
        self.assertEqual(first.get_method(), "GET")

    def test_response_bounds_and_invalid_origins_fail_closed(self) -> None:
        for body in (b"[", b"x" * 524289):
            opener = Mock()
            opener.open.return_value = io.BytesIO(body)
            with patch("urllib.request.build_opener", return_value=opener):
                with self.assertRaises(DokployError):
                    DokployDeployment(
                        "https://deploy.example.test", "test-key", "approved-compose"
                    ).status()
        with self.assertRaises(DokployError):
            DokployDeployment(
                "https://user:password@example.test", "test-key", "approved-compose"
            )

    def test_api_key_requires_https_outside_loopback(self) -> None:
        with self.assertRaisesRegex(DokployError, "require HTTPS"):
            DokployDeployment("http://deploy.example.test", "test-key", "approved")
        for origin in ("http://127.0.0.1:3000", "http://[::1]:3000", "http://localhost"):
            with self.subTest(origin=origin):
                self.assertEqual(DokployDeployment(origin, "test-key", "approved").origin, origin)

    def test_loopback_status_connects_directly_even_with_an_http_proxy(self) -> None:
        proxy = {"http": "http://127.0.0.1:8080"}
        ok = b"HTTP/1.0 200 OK\r\n\r\n"
        with (
            patch("urllib.request.getproxies", return_value=proxy),
            patch("urllib.request.proxy_bypass", return_value=False),
            patch("socket.create_connection") as connect,
        ):
            connect.return_value.makefile.side_effect = [
                io.BytesIO(ok + b'{"appName":"reviews","composeType":"stack"}'),
                io.BytesIO(ok + b"[]"),
            ]
            DokployDeployment("http://127.0.0.1:3000", "test-key", "approved").status()
        self.assertEqual(
            [call.args[0] for call in connect.call_args_list], [("127.0.0.1", 3000)] * 2
        )

    def test_missing_configuration_is_explicit_and_viewers_are_denied(self) -> None:
        class Auth:
            def current_owner(self) -> object:
                return object()

        auth = Auth()
        app = FastAPI()
        with patch.dict(os.environ, {}, clear=True):
            app.include_router(create_router(auth))  # type: ignore[arg-type]
        client = TestClient(app)
        self.assertFalse(client.get("/api/deployment").json()["configured"])

        def denied() -> None:
            raise HTTPException(403, "Forbidden")

        app.dependency_overrides[auth.current_owner] = denied
        self.assertEqual(client.get("/api/deployment").status_code, 403)

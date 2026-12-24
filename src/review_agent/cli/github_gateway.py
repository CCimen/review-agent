"""Serve the private deterministic Review Agent GitHub gateway."""

from __future__ import annotations

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import os
import signal
import sys
import threading
from time import monotonic
from typing import Mapping, cast

import psycopg

from ..github.app_auth import (
    GitHubAppConfigurationError,
    GitHubAppTokenService,
    load_private_key_file,
)
from ..github.gateway import (
    ACKNOWLEDGE_FEEDBACK_PATH,
    ACKNOWLEDGE_REVIEW_PATH,
    AUTHORIZE_FEEDBACK_DELIVERY_PATH,
    AUTHORIZE_REVIEW_DELIVERY_PATH,
    OPERATOR_SMOKE_PATH,
    OPERATOR_STATUS_PATH,
    READ_REVIEW_SOURCE_PATH,
    DeliveryLeaseIdentity,
    FeedbackAcknowledgementRequest,
    GitHubGatewayProtocolError,
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
    OperatorSmokeRequest,
    ReviewAcknowledgementRequest,
    ReviewSourceRequest,
    ReviewGitHubGateway,
)
from ..github.publication_gateway import (
    EXECUTE_REVIEW_PUBLICATION_PATH,
    PublicationGatewayRequest,
    ReviewPublicationGateway,
    result_mapping,
)
from ..postgres.runtime import (
    PostgreSQLRuntime,
    PostgreSQLRuntimeError,
    PostgreSQLRuntimeRole,
)
from ..settings import ReviewAgentSettings
from ..postgres.deployment_settings import apply_at_startup
from ..code_graph.contract import (
    GRAPH_EMBEDDINGS_PATH,
    GraphError,
    GraphIdentity,
    GraphPolicy,
)


logger = logging.getLogger(__name__)
_MAX_REQUEST_BYTES = 4_096
_MAX_PUBLICATION_REQUEST_BYTES = 1_500_000
_DEFAULT_MAX_CONCURRENT_REQUESTS = 8
_REQUEST_TIMEOUT_SECONDS = 40


class GitHubGatewayConfigurationError(ValueError):
    """The private gateway cannot start from its supplied configuration."""


def _positive_integer(name: str, default: int | None = None) -> int:
    raw_default = "" if default is None else str(default)
    raw = os.environ.get(name, raw_default).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise GitHubGatewayConfigurationError(f"{name} must be an integer") from exc
    if value < 1:
        raise GitHubGatewayConfigurationError(f"{name} must be positive")
    return value


def _private_key() -> str:
    raw_path = os.environ.get("REVIEW_AGENT_GITHUB_APP_PRIVATE_KEY_FILE", "").strip()
    if not raw_path:
        raise GitHubGatewayConfigurationError(
            "REVIEW_AGENT_GITHUB_APP_PRIVATE_KEY_FILE is required"
        )
    try:
        return load_private_key_file(raw_path)
    except GitHubAppConfigurationError as exc:
        raise GitHubGatewayConfigurationError(str(exc)) from exc


def _operator_key() -> str:
    value = os.environ.get("API_SERVER_KEY", "").strip()
    if not value:
        raise GitHubGatewayConfigurationError("API_SERVER_KEY is required")
    try:
        value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise GitHubGatewayConfigurationError(
            "API_SERVER_KEY must contain ASCII characters"
        ) from exc
    return value


class GatewayRequestHandler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(_REQUEST_TIMEOUT_SECONDS)

    def do_GET(self) -> None:
        server = self._server()
        if self.path == "/health":
            self._write(200, {"status": "ok"})
            return
        if self.path == "/ready":
            try:
                server.runtime.readiness()
            except (PostgreSQLRuntimeError, psycopg.Error):
                self._write(503, {"status": "not_ready"})
                return
            self._write(200, {"status": "ready"})
            return
        if self.path == OPERATOR_STATUS_PATH:
            if not self._operator_authorized(server):
                self._write(401, {"reason": "operator_authentication_required"})
                return
            self._operator_status(server)
            return
        self._write(404, {"reason": "not_found"})

    def do_POST(self) -> None:
        server = self._server()
        if self.path not in {
            ACKNOWLEDGE_FEEDBACK_PATH,
            ACKNOWLEDGE_REVIEW_PATH,
            AUTHORIZE_FEEDBACK_DELIVERY_PATH,
            AUTHORIZE_REVIEW_DELIVERY_PATH,
            READ_REVIEW_SOURCE_PATH,
            GRAPH_EMBEDDINGS_PATH,
            EXECUTE_REVIEW_PUBLICATION_PATH,
            OPERATOR_SMOKE_PATH,
        }:
            self._write(404, {"reason": "not_found"})
            return
        if self.path == OPERATOR_SMOKE_PATH and not self._operator_authorized(server):
            self._write(401, {"reason": "operator_authentication_required"})
            return
        if not server.acquire_request_slot():
            self._write(503, {"reason": "github_gateway_busy"})
            return
        try:
            if self.path in {
                AUTHORIZE_REVIEW_DELIVERY_PATH,
                AUTHORIZE_FEEDBACK_DELIVERY_PATH,
            }:
                self._authorize(server, feedback=self.path == AUTHORIZE_FEEDBACK_DELIVERY_PATH)
            elif self.path == ACKNOWLEDGE_REVIEW_PATH:
                self._acknowledge_review(server)
            elif self.path == ACKNOWLEDGE_FEEDBACK_PATH:
                self._acknowledge_feedback(server)
            elif self.path == READ_REVIEW_SOURCE_PATH:
                self._read_source(server)
            elif self.path == GRAPH_EMBEDDINGS_PATH:
                self._embed_code_graph(server)
            elif self.path == OPERATOR_SMOKE_PATH:
                self._operator_smoke(server)
            else:
                self._execute_publication(server)
        finally:
            server.release_request_slot()

    def _acknowledge_review(self, server: "GatewayServer") -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._write(411, {"reason": "missing_length"})
            return
        if length < 1:
            self._write(411, {"reason": "missing_length"})
            return
        if length > _MAX_REQUEST_BYTES:
            self._write(413, {"reason": "payload_too_large"})
            return
        try:
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(decoded, dict):
                raise GitHubGatewayProtocolError("gateway request must be an object")
            request = ReviewAcknowledgementRequest.from_mapping(
                cast(Mapping[str, object], decoded)
            )
            acknowledged = server.gateway.acknowledge_review(
                run_id=request.run_id,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, GitHubGatewayProtocolError):
            self._write(400, {"reason": "invalid_gateway_request"})
            return
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except (PostgreSQLRuntimeError, psycopg.Error):
            self._write(503, {"reason": "github_gateway_database_unavailable"})
            return
        except Exception as exc:
            logger.error(
                "GitHub gateway review acknowledgement failed: %s",
                type(exc).__name__,
            )
            self._write(500, {"reason": "github_gateway_internal_error"})
            return
        self._write(200, {"acknowledged": acknowledged})

    def _authorize(self, server: "GatewayServer", *, feedback: bool) -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._write(411, {"reason": "missing_length"})
            return
        if length < 1:
            self._write(411, {"reason": "missing_length"})
            return
        if length > _MAX_REQUEST_BYTES:
            self._write(413, {"reason": "payload_too_large"})
            return
        try:
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(decoded, dict):
                raise GitHubGatewayProtocolError("gateway request must be an object")
            identity = DeliveryLeaseIdentity.from_mapping(
                cast(Mapping[str, object], decoded)
            )
            operation = (
                server.gateway.authorize_feedback_delivery
                if feedback
                else server.gateway.authorize_review_delivery
            )
            authorized = operation(
                delivery_id=identity.delivery_id,
                lease_owner=identity.lease_owner,
                lease_generation=identity.lease_generation,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, GitHubGatewayProtocolError):
            self._write(400, {"reason": "invalid_gateway_request"})
            return
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except (PostgreSQLRuntimeError, psycopg.Error):
            self._write(503, {"reason": "github_gateway_database_unavailable"})
            return
        except Exception as exc:
            logger.error(
                "GitHub gateway operation failed: %s", type(exc).__name__
            )
            self._write(500, {"reason": "github_gateway_internal_error"})
            return
        self._write(200, authorized.to_mapping())

    def _acknowledge_feedback(self, server: "GatewayServer") -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._write(411, {"reason": "missing_length"})
            return
        if length < 1:
            self._write(411, {"reason": "missing_length"})
            return
        if length > _MAX_REQUEST_BYTES:
            self._write(413, {"reason": "payload_too_large"})
            return
        try:
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(decoded, dict):
                raise GitHubGatewayProtocolError("gateway request must be an object")
            request = FeedbackAcknowledgementRequest.from_mapping(
                cast(Mapping[str, object], decoded)
            )
            acknowledged = server.gateway.acknowledge_feedback(
                delivery_id=request.delivery_id,
                lease_owner=request.lease_owner,
                lease_generation=request.lease_generation,
                status=request.status,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, GitHubGatewayProtocolError):
            self._write(400, {"reason": "invalid_gateway_request"})
            return
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except (PostgreSQLRuntimeError, psycopg.Error):
            self._write(503, {"reason": "github_gateway_database_unavailable"})
            return
        except Exception as exc:
            logger.error(
                "GitHub gateway feedback acknowledgement failed: %s",
                type(exc).__name__,
            )
            self._write(500, {"reason": "github_gateway_internal_error"})
            return
        self._write(200, {"acknowledged": acknowledged})

    def _read_source(self, server: "GatewayServer") -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._write(411, {"reason": "missing_length"})
            return
        if length < 1:
            self._write(411, {"reason": "missing_length"})
            return
        if length > _MAX_REQUEST_BYTES:
            self._write(413, {"reason": "payload_too_large"})
            return
        transfer = 0
        response_started = False
        try:
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(decoded, dict):
                raise GitHubGatewayProtocolError("gateway request must be an object")
            request = ReviewSourceRequest.from_mapping(
                cast(Mapping[str, object], decoded)
            )
            if request.operation in {"archive", "large_diff"}:
                archive = request.operation == "archive"
                transfer = server.acquire_transfer(archive=archive)
                if not transfer:
                    self._write(503, {"reason": "code_graph_archive_busy" if archive else "large_diff_busy"})
                    return
            result = server.gateway.read_review_source(request)
            response_started = True
            if isinstance(result, bytes):
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
            else:
                self._write(200, result.to_mapping())
        except (json.JSONDecodeError, UnicodeDecodeError, GitHubGatewayProtocolError):
            self._write(400, {"reason": "invalid_gateway_request"})
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
        except (PostgreSQLRuntimeError, psycopg.Error):
            self._write(503, {"reason": "github_gateway_database_unavailable"})
        except Exception as exc:
            logger.error("GitHub gateway source operation failed: %s", type(exc).__name__)
            if not response_started:
                self._write(500, {"reason": "github_gateway_internal_error"})
        finally:
            if transfer:
                server.release_transfer(transfer)

    def _embed_code_graph(self, server: "GatewayServer") -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
            token = self.headers.get("Authorization", "")
            if not token.startswith("Bearer ") or len(token) > 512 or not 1 <= length <= 600_000:
                raise GraphError("invalid graph embedding request")
            identity_value = json.loads(base64.b64decode(token[7:], validate=True))
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(identity_value, dict) or not isinstance(decoded, dict):
                raise GraphError("invalid graph embedding request")
            identity = GraphIdentity.from_mapping(cast(dict[str, object], identity_value))
            result = server.gateway.embed_code_graph(identity, cast(dict[str, object], decoded))
        except (ValueError, UnicodeError, GraphError):
            self._write(400, {"reason": "invalid_graph_embedding_request"})
            return
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except Exception as exc:
            logger.error("Graph embedding request failed: %s", type(exc).__name__)
            self._write(503, {"reason": "code_graph_embeddings_unavailable"})
            return
        self._write(200, result)

    def _execute_publication(self, server: "GatewayServer") -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._write(411, {"reason": "missing_length"})
            return
        if length < 1:
            self._write(411, {"reason": "missing_length"})
            return
        if length > _MAX_PUBLICATION_REQUEST_BYTES:
            self._write(413, {"reason": "payload_too_large"})
            return
        try:
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(decoded, dict):
                raise GitHubGatewayProtocolError("gateway request must be an object")
            request = PublicationGatewayRequest.from_mapping(
                cast(Mapping[str, object], decoded)
            )
            result = server.publication_gateway.execute(request)
        except (json.JSONDecodeError, UnicodeDecodeError, GitHubGatewayProtocolError):
            self._write(400, {"reason": "invalid_gateway_request"})
            return
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except (PostgreSQLRuntimeError, psycopg.Error):
            self._write(503, {"reason": "github_gateway_database_unavailable"})
            return
        except Exception as exc:
            logger.error(
                "GitHub gateway publication operation failed: %s", type(exc).__name__
            )
            self._write(500, {"reason": "github_gateway_internal_error"})
            return
        # Encode each string separately so one emoji cannot widen a whole
        # comment thread in memory. Lone surrogates stay escaped as JSON \uXXXX.
        body = bytearray()
        encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
        for chunk in encoder.iterencode(result_mapping(result)):
            body.extend(chunk.encode("utf-8", errors="backslashreplace"))
        self._write_json_bytes(200, body)

    def _operator_authorized(self, server: "GatewayServer") -> bool:
        supplied = self.headers.get("Authorization", "")
        return hmac.compare_digest(
            supplied.encode("latin-1"),
            f"Bearer {server.operator_key}".encode("ascii"),
        )

    def _operator_status(self, server: "GatewayServer") -> None:
        try:
            result = server.gateway.operator_status()
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except Exception as exc:
            logger.error("GitHub gateway operator status failed: %s", type(exc).__name__)
            self._write(500, {"reason": "github_gateway_internal_error"})
            return
        self._write(200, result.to_mapping())

    def _operator_smoke(self, server: "GatewayServer") -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._write(411, {"reason": "missing_length"})
            return
        if length < 1:
            self._write(411, {"reason": "missing_length"})
            return
        if length > _MAX_REQUEST_BYTES:
            self._write(413, {"reason": "payload_too_large"})
            return
        try:
            decoded = json.loads(self.rfile.read(length))
            if not isinstance(decoded, dict):
                raise GitHubGatewayProtocolError("gateway request must be an object")
            request = OperatorSmokeRequest.from_mapping(
                cast(Mapping[str, object], decoded)
            )
            result = server.gateway.operator_smoke(
                repository=request.repository,
                pr_number=request.pr_number,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, GitHubGatewayProtocolError):
            self._write(400, {"reason": "invalid_gateway_request"})
            return
        except GitHubGatewayRejected as exc:
            self._write(409, {"reason": exc.reason})
            return
        except GitHubGatewayRetryable as exc:
            self._write_retryable(exc)
            return
        except (PostgreSQLRuntimeError, psycopg.Error):
            self._write(503, {"reason": "github_gateway_database_unavailable"})
            return
        except Exception as exc:
            logger.error("GitHub gateway operator smoke failed: %s", type(exc).__name__)
            self._write(500, {"reason": "github_gateway_internal_error"})
            return
        self._write(200, result.to_mapping())

    def _server(self) -> "GatewayServer":
        return cast(GatewayServer, self.server)

    def _write_retryable(self, exc: GitHubGatewayRetryable) -> None:
        value: dict[str, object] = {"reason": exc.reason}
        if exc.retry_at is not None:
            value["retry_at"] = exc.retry_at.isoformat()
        self._write(503, value)

    def _write(self, status: int, value: Mapping[str, object]) -> None:
        body = json.dumps(value, separators=(",", ":")).encode("utf-8")
        self._write_json_bytes(status, body)

    def _write_json_bytes(self, status: int, body: bytes | bytearray) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        logger.info(format, *args)


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        gateway: ReviewGitHubGateway,
        publication_gateway: ReviewPublicationGateway,
        runtime: PostgreSQLRuntime,
        max_concurrent_requests: int,
        operator_key: str,
    ) -> None:
        super().__init__(address, GatewayRequestHandler)
        self.gateway = gateway
        self.publication_gateway = publication_gateway
        self.runtime = runtime
        self.operator_key = operator_key
        self._request_slots = threading.BoundedSemaphore(max_concurrent_requests)
        # A graph archive can consume 64 MiB. Keep it exclusive with Git and
        # reserve handlers for ordinary reads while a comparison is in flight.
        self._transfer_limit = max(1, min(3, max_concurrent_requests - 1))
        self._transfers = 0
        self._transfer_lock = threading.Lock()
        self._next_sweep = monotonic() + 30

    def service_actions(self) -> None:
        now = monotonic()
        if now >= self._next_sweep:
            self._next_sweep = now + 30
            self.gateway.expire_idle_sources()

    def acquire_transfer(self, *, archive: bool) -> int:
        slots = self._transfer_limit if archive else 1
        with self._transfer_lock:
            if self._transfers + slots > self._transfer_limit:
                return 0
            self._transfers += slots
            return slots

    def release_transfer(self, slots: int) -> None:
        with self._transfer_lock:
            self._transfers -= slots

    def acquire_request_slot(self) -> bool:
        return self._request_slots.acquire(blocking=False)

    def release_request_slot(self) -> None:
        self._request_slots.release()


def serve(host: str, port: int) -> None:
    settings = ReviewAgentSettings.from_environment()
    app_id = _positive_integer("REVIEW_AGENT_GITHUB_APP_ID")
    private_key = _private_key()
    runtime = PostgreSQLRuntime(
        settings.postgres_database_url,
        role=PostgreSQLRuntimeRole.ADMISSION,
    )
    runtime.open()
    apply_at_startup(runtime, "gateway")
    tokens = GitHubAppTokenService(
        app_id=app_id,
        private_key_pem=private_key,
        postgres=runtime,
        profile=settings.profile,
    )
    server = GatewayServer(
        (host, port),
        gateway=ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile=settings.profile,
            graph_policy=GraphPolicy.from_environment(os.environ),
        ),
        publication_gateway=ReviewPublicationGateway(
            postgres=runtime,
            tokens=tokens,
            profile=settings.profile,
        ),
        runtime=runtime,
        max_concurrent_requests=_positive_integer(
            "REVIEW_AGENT_GITHUB_GATEWAY_MAX_CONCURRENT_REQUESTS",
            _DEFAULT_MAX_CONCURRENT_REQUESTS,
        ),
        operator_key=_operator_key(),
    )

    def request_stop(_signal: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    logger.info("Review Agent GitHub gateway listening on %s:%d", host, port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        runtime.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve",))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8646)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(levelname)s %(name)s %(message)s",
    )
    try:
        serve(str(args.host), int(args.port))
    except GitHubGatewayConfigurationError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

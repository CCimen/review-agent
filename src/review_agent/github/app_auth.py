"""Repository-scoped GitHub App credentials for Review Agent reads."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping, Sequence
from typing import Final, Literal, cast
from weakref import WeakValueDictionary

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from ..postgres import github_app
from ..postgres.runtime import PostgreSQLRuntime
from ..https import (
    SameOriginHttpsRedirectHandler,
    https_api_origin,
)
from .client import is_github_rate_limit_error, github_retry_at


_TOKEN_REFRESH_MARGIN: Final = timedelta(minutes=5)
_JWT_LIFETIME: Final = timedelta(minutes=9)
_JWT_CLOCK_SKEW: Final = timedelta(seconds=60)
APP_REQUEST_TIMEOUT_SECONDS: Final = 15
_MAX_INSTALLATION_TOKEN_RESPONSE_BYTES: Final = 65_536
_DEFAULT_GITHUB_API_RESPONSE_BYTES: Final = 4 * 1024 * 1024
_MAX_PRIVATE_KEY_BYTES: Final = 64 * 1024
GitHubAppTokenPurpose = Literal["review_read", "publication", "documentation_publication"]
_PURPOSE_PERMISSIONS: Final[dict[GitHubAppTokenPurpose, dict[str, str]]] = {
    "review_read": {
        "contents": "read",
        "issues": "read",
        "pull_requests": "read",
    },
    "publication": {
        "issues": "write",
        "pull_requests": "write",
    },
    "documentation_publication": {
        "issues": "write", "pull_requests": "write", "checks": "write",
    },
}


class GitHubAppTokenError(RuntimeError):
    """A repository-scoped installation token could not be obtained."""


class GitHubAppTokenRetryable(GitHubAppTokenError):
    """Token exchange may succeed when retried later."""

    def __init__(self, message: str, *, retry_at: datetime | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


class GitHubAppTokenPermanent(GitHubAppTokenError):
    """Token exchange failed in a way that requires configuration or state repair."""


class GitHubAppConfigurationError(ValueError):
    """GitHub App credentials are missing or invalid."""


@dataclass(frozen=True, slots=True)
class InstallationToken:
    value: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class GitHubAppIdentity:
    provider_app_id: int
    slug: str
    owner_login: str
    permissions: tuple[tuple[str, str], ...]
    events: tuple[str, ...]
    owner_type: Literal["User", "Organization"] | None = None


@dataclass(frozen=True, slots=True)
class VerifiedInstallationRepository:
    provider_repository_id: int
    full_name: str
    # The exact metadata-only token that proved access, never cached.
    token: InstallationToken


@dataclass(frozen=True, slots=True)
class _CachedToken:
    token: InstallationToken
    provider_installation_id: int


def load_private_key_file(
    path: str | Path, *, maximum_bytes: int = _MAX_PRIVATE_KEY_BYTES
) -> str:
    """Read one bounded, non-symlink, regular UTF-8 private-key file."""
    if isinstance(maximum_bytes, bool) or maximum_bytes < 1:
        raise ValueError("maximum_bytes must be positive")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise GitHubAppConfigurationError(
            "GitHub App private key file could not be opened"
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise GitHubAppConfigurationError(
                "GitHub App private key must be a regular file"
            )
        if metadata.st_size > maximum_bytes:
            raise GitHubAppConfigurationError(
                "GitHub App private key file exceeds the size limit"
            )
        with os.fdopen(descriptor, "rb", closefd=True) as handle:
            descriptor = -1
            raw = handle.read(maximum_bytes + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > maximum_bytes:
        raise GitHubAppConfigurationError(
            "GitHub App private key file exceeds the size limit"
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GitHubAppConfigurationError(
            "GitHub App private key file must be UTF-8 PEM"
        ) from exc


class GitHubAppAuthenticator:
    """Own GitHub App JWTs, installation tokens, and bounded provider reads."""

    def __init__(
        self,
        *,
        app_id: int,
        private_key_pem: str,
        api_url: str = "https://api.github.com",
        response_byte_limit: int = _DEFAULT_GITHUB_API_RESPONSE_BYTES,
    ) -> None:
        if isinstance(app_id, bool) or app_id < 1:
            raise ValueError("app_id must be positive")
        if not private_key_pem.strip():
            raise ValueError("private_key_pem is required")
        try:
            private_key = serialization.load_pem_private_key(
                private_key_pem.encode("utf-8"), password=None
            )
        except (TypeError, ValueError) as exc:
            raise GitHubAppConfigurationError(
                "private_key_pem must contain a valid RSA private key"
            ) from exc
        if not isinstance(private_key, RSAPrivateKey):
            raise GitHubAppConfigurationError(
                "private_key_pem must contain a valid RSA private key"
            )
        if isinstance(response_byte_limit, bool) or response_byte_limit < 1:
            raise ValueError("response_byte_limit must be positive")
        https_api_origin(api_url)
        self._app_id = app_id
        self._private_key = private_key
        self._api_url = api_url.rstrip("/")
        self._response_byte_limit = response_byte_limit
        self._opener = urllib.request.build_opener(SameOriginHttpsRedirectHandler())

    def app_json(self, path: str, *, now: datetime | None = None) -> object:
        """Read one App-authenticated GitHub JSON resource."""
        return self._request_json(path, credential=self._app_jwt(now))

    def app_identity(self) -> GitHubAppIdentity:
        """Return current bounded App metadata with App JWT authentication."""
        result = self.app_json("/app")
        if not isinstance(result, Mapping):
            raise GitHubAppTokenPermanent("GitHub App metadata was invalid")
        metadata = cast(Mapping[str, object], result)
        provider_app_id = metadata.get("id")
        slug = metadata.get("slug")
        raw_owner = metadata.get("owner")
        raw_permissions = metadata.get("permissions")
        raw_events = metadata.get("events")
        if not isinstance(raw_owner, Mapping):
            raise GitHubAppTokenPermanent("GitHub App metadata was invalid")
        owner = cast(Mapping[object, object], raw_owner)
        owner_login = owner.get("login")
        if (
            type(provider_app_id) is not int
            or provider_app_id < 1
            or not isinstance(slug, str)
            or not slug
            or slug != slug.strip()
            or not isinstance(owner_login, str)
            or not owner_login
            or owner_login != owner_login.strip()
            or not isinstance(raw_permissions, Mapping)
            or not isinstance(raw_events, (list, tuple))
        ):
            raise GitHubAppTokenPermanent("GitHub App metadata was invalid")
        permission_mapping = cast(Mapping[object, object], raw_permissions)
        event_values = cast(Sequence[object], raw_events)
        if any(
            not isinstance(name, str) or not isinstance(level, str)
            for name, level in permission_mapping.items()
        ) or any(not isinstance(event, str) or not event for event in event_values):
            raise GitHubAppTokenPermanent("GitHub App metadata was invalid")
        permissions = tuple(sorted(cast(Mapping[str, str], permission_mapping).items()))
        events = tuple(cast(Sequence[str], event_values))
        if len(set(events)) != len(events):
            raise GitHubAppTokenPermanent("GitHub App metadata was invalid")
        return GitHubAppIdentity(
            provider_app_id=provider_app_id,
            slug=slug,
            owner_login=owner_login,
            permissions=permissions,
            events=events,
            owner_type=(
                cast(Literal["User", "Organization"], owner["type"])
                if owner.get("type") in ("User", "Organization")
                else None
            ),
        )

    def installation_json(self, path: str, token: InstallationToken) -> object:
        """Read one installation-authenticated GitHub JSON resource."""
        return self._request_json(path, credential=token.value)

    def installation_token(
        self,
        provider_installation_id: int,
        *,
        repository_ids: Sequence[int] | None = None,
        repositories: Sequence[str] | None = None,
        permissions: Mapping[str, str] | None = None,
        now: datetime | None = None,
    ) -> InstallationToken:
        """Mint one in-memory installation token, optionally reduced in scope."""
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if isinstance(provider_installation_id, bool) or provider_installation_id < 1:
            raise ValueError("provider_installation_id must be positive")
        payload: dict[str, object] = {}
        if repositories is not None:
            names = tuple(repositories)
            if (
                repository_ids is not None
                or not names
                or len(names) > 500
                or any(
                    not name or len(name) > 100 or "/" in name or name != name.strip()
                    for name in names
                )
            ):
                raise ValueError(
                    "repositories must contain repository names and cannot be combined with repository_ids"
                )
            payload["repositories"] = names
        if repository_ids is not None:
            normalized_ids = tuple(repository_ids)
            if not normalized_ids or any(
                isinstance(value, bool) or value < 1 for value in normalized_ids
            ):
                raise ValueError("repository_ids must contain positive IDs")
            payload["repository_ids"] = normalized_ids
        if permissions is not None:
            payload["permissions"] = dict(permissions)
        result = self._request_json(
            f"/app/installations/{provider_installation_id}/access_tokens",
            credential=self._app_jwt(moment),
            method="POST",
            payload=payload,
            response_byte_limit=_MAX_INSTALLATION_TOKEN_RESPONSE_BYTES,
        )
        if not isinstance(result, Mapping):
            raise GitHubAppTokenPermanent(
                "GitHub installation token response was invalid"
            )
        typed_result = cast(Mapping[str, object], result)
        try:
            value = typed_result["token"]
            raw_expiry = typed_result["expires_at"]
            if not isinstance(raw_expiry, str):
                raise TypeError
            expires_at = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise GitHubAppTokenPermanent(
                "GitHub installation token response was invalid"
            ) from exc
        if not isinstance(value, str) or not value or expires_at.tzinfo is None:
            raise GitHubAppTokenPermanent(
                "GitHub installation token response was invalid"
            )
        if permissions is not None:
            raw_permissions = typed_result.get("permissions")
            if not isinstance(raw_permissions, Mapping):
                raise GitHubAppTokenPermanent(
                    "GitHub installation token permissions were invalid"
                )
            granted_permissions = cast(Mapping[object, object], raw_permissions)
            if any(
                not isinstance(name, str) or not isinstance(level, str)
                for name, level in granted_permissions.items()
            ):
                raise GitHubAppTokenPermanent(
                    "GitHub installation token permissions were invalid"
                )
            expected_permissions = dict(permissions)
            normalized_permissions = cast(Mapping[str, str], granted_permissions)
            if any(
                normalized_permissions.get(name) != level
                for name, level in expected_permissions.items()
            ):
                raise GitHubAppTokenPermanent(
                    "GitHub installation token permissions did not match the requested scope"
                )
            unexpected_permissions = set(normalized_permissions).difference(
                expected_permissions, {"metadata"}
            )
            if (
                unexpected_permissions
                or normalized_permissions.get("metadata", "read") != "read"
            ):
                raise GitHubAppTokenPermanent(
                    "GitHub installation token permissions exceeded the requested scope"
                )
        if expires_at - moment <= _TOKEN_REFRESH_MARGIN:
            raise GitHubAppTokenPermanent("GitHub installation token expires too soon")
        return InstallationToken(value=value, expires_at=expires_at)

    @property
    def opener(self) -> urllib.request.OpenerDirector:
        """Expose the HTTP seam for the repository token owner's focused tests."""
        return self._opener

    def _app_jwt(self, now: datetime | None) -> str:
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        issued_at = moment - _JWT_CLOCK_SKEW
        return jwt.encode(
            {
                "iat": int(issued_at.timestamp()),
                "exp": int((issued_at + _JWT_LIFETIME).timestamp()),
                "iss": str(self._app_id),
            },
            self._private_key,
            algorithm="RS256",
        )

    def _request_json(
        self,
        path: str,
        *,
        credential: str,
        method: str = "GET",
        payload: Mapping[str, object] | None = None,
        response_byte_limit: int | None = None,
    ) -> object:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("GitHub API path must be absolute")
        raw_payload = (
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else None
        )
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {credential}",
            "User-Agent": "Review-Agent/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if raw_payload is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{self._api_url}{path}",
            data=raw_payload,
            method=method,
            headers=headers,
        )
        byte_limit = response_byte_limit or self._response_byte_limit
        try:
            with self._opener.open(
                request, timeout=APP_REQUEST_TIMEOUT_SECONDS
            ) as response:
                raw_result = response.read(byte_limit + 1)
                if len(raw_result) > byte_limit:
                    raise GitHubAppTokenPermanent(
                        "GitHub App response exceeded the configured size limit"
                    )
                return json.loads(raw_result)
        except urllib.error.HTTPError as exc:
            rate_limited = is_github_rate_limit_error(exc)
            retryable = (
                exc.code in {408, 425, 429}
                or exc.code >= 500
                or rate_limited
            )
            retry_at = (
                github_retry_at(exc, rate_limited=rate_limited)
                if retryable
                else None
            )
            exc.close()
            if retryable:
                raise GitHubAppTokenRetryable(
                    "GitHub App request is temporarily unavailable",
                    retry_at=retry_at,
                ) from exc
            raise GitHubAppTokenPermanent("GitHub rejected the App request") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise GitHubAppTokenRetryable(
                "GitHub App request is temporarily unavailable"
            ) from exc
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise GitHubAppTokenPermanent("GitHub App response was invalid") from exc


class GitHubAppTokenService:
    """Mint and briefly cache one of the two code-owned repository token scopes."""

    def __init__(
        self,
        *,
        app_id: int,
        private_key_pem: str,
        postgres: PostgreSQLRuntime,
        profile: str,
        api_url: str = "https://api.github.com",
    ) -> None:
        self._authenticator = GitHubAppAuthenticator(
            app_id=app_id,
            private_key_pem=private_key_pem,
            api_url=api_url,
        )
        self._postgres = postgres
        self._profile = profile.strip()
        if not self._profile:
            raise GitHubAppConfigurationError("profile is required")
        self._cache: dict[tuple[int, GitHubAppTokenPurpose], _CachedToken] = {}
        self._bot_login: str | None = None
        self._bot_login_lock = threading.Lock()
        self._locks: WeakValueDictionary[
            tuple[int, GitHubAppTokenPurpose], threading.Lock
        ] = WeakValueDictionary()
        self._locks_guard = threading.Lock()
        # Retain this internal seam for existing focused HTTP tests.
        self._opener = self._authenticator.opener

    def app_identity(self) -> GitHubAppIdentity:
        return self._authenticator.app_identity()

    def app_bot_login(self) -> str:
        """Return the stable bot login derived with App JWT authentication."""
        with self._bot_login_lock:
            if self._bot_login is None:
                self._bot_login = f"{self.app_identity().slug}[bot]"
            return self._bot_login

    def verify_installation_repository(
        self,
        provider_installation_id: int,
        provider_repository_id: int,
        expected_full_name: str,
    ) -> VerifiedInstallationRepository:
        """Prove current installation access with one exact metadata-only token.

        The token is returned for the reads that must precede activation.
        """
        if type(provider_installation_id) is not int or provider_installation_id < 1:
            raise ValueError("provider_installation_id must be positive")
        if type(provider_repository_id) is not int or provider_repository_id < 1:
            raise ValueError("provider_repository_id must be positive")
        expected = expected_full_name.strip()
        if not expected or len(expected) > 260:
            raise ValueError("expected_full_name is invalid")
        token = self._authenticator.installation_token(
            provider_installation_id,
            repository_ids=(provider_repository_id,),
            permissions={"metadata": "read"},
        )
        result = self._authenticator.installation_json(
            f"/repositories/{provider_repository_id}", token
        )
        if not isinstance(result, Mapping):
            raise GitHubAppTokenPermanent("GitHub repository metadata was invalid")
        metadata = cast(Mapping[str, object], result)
        identifier = metadata.get("id")
        full_name = metadata.get("full_name")
        if (
            type(identifier) is not int
            or identifier != provider_repository_id
            or not isinstance(full_name, str)
            or not full_name
            or len(full_name) > 260
            or full_name.casefold() != expected.casefold()
        ):
            raise GitHubAppTokenPermanent("GitHub repository identity did not match")
        return VerifiedInstallationRepository(
            provider_repository_id=identifier,
            full_name=full_name,
            token=token,
        )

    def token_for(
        self,
        provider_repository_id: int,
        *,
        purpose: GitHubAppTokenPurpose = "review_read",
        now: datetime | None = None,
    ) -> InstallationToken:
        """Return a token only after reauthorizing current PostgreSQL state."""
        if purpose not in _PURPOSE_PERMISSIONS:
            raise ValueError("unsupported GitHub App token purpose")
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        cache_key = (provider_repository_id, purpose)
        lock = self._scope_lock(cache_key)
        with lock:
            try:
                authorization = self._authorize(provider_repository_id, purpose)
            except github_app.GitHubAppRepositoryUnauthorized:
                self._cache.pop(cache_key, None)
                raise
            cached = self._cache.get(cache_key)
            if (
                cached is not None
                and cached.provider_installation_id
                == authorization.provider_installation_id
                and cached.token.expires_at - moment > _TOKEN_REFRESH_MARGIN
            ):
                return cached.token
            token = self._exchange(authorization, purpose, moment)
            self._cache[cache_key] = _CachedToken(
                token=token,
                provider_installation_id=authorization.provider_installation_id,
            )
            return token

    def invalidate(
        self,
        provider_repository_id: int,
        *,
        purpose: GitHubAppTokenPurpose = "review_read",
    ) -> None:
        """Forget one cached repository token before a single credential retry."""
        if type(provider_repository_id) is not int or provider_repository_id < 1:
            raise ValueError("provider_repository_id must be positive")
        cache_key = (provider_repository_id, purpose)
        with self._scope_lock(cache_key):
            self._cache.pop(cache_key, None)

    def _scope_lock(
        self, cache_key: tuple[int, GitHubAppTokenPurpose]
    ) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(cache_key, threading.Lock())

    def _authorize(
        self,
        provider_repository_id: int,
        purpose: GitHubAppTokenPurpose,
    ) -> github_app.GitHubAppAuthorization:
        with self._postgres.transaction() as connection:
            if purpose == "documentation_publication":
                return github_app.authorize_documentation_review(
                    connection, provider_repository_id, profile_key=self._profile,
                )
            if purpose == "publication":
                return github_app.authorize_review_publication(
                    connection,
                    provider_repository_id,
                    profile_key=self._profile,
                )
            return github_app.authorize_review_read(
                connection,
                provider_repository_id,
                profile_key=self._profile,
            )

    def _exchange(
        self,
        authorization: github_app.GitHubAppAuthorization,
        purpose: GitHubAppTokenPurpose,
        now: datetime,
    ) -> InstallationToken:
        return self._authenticator.installation_token(
            authorization.provider_installation_id,
            repository_ids=(authorization.provider_repository_id,),
            permissions=_PURPOSE_PERMISSIONS[purpose],
            now=now,
        )

"""Administrator settings transport with revision preconditions and audit history."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.json_schema import SkipJsonSchema

from .. import application as console_application
from ..auth import ConsoleAuth
from ...postgres.team_access import AccessRequest
from ...deployment_settings import DeploymentSettings
from ...postgres import deployment_settings as store
from ...postgres.runtime import PostgreSQLRuntime


class SaveSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    expected_defaults_revision: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None,
        description="Use defaults_revision from GET /api/settings to reject changed deployment defaults with 409.",
    )
    settings: DeploymentSettings
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("expected_defaults_revision")
    @classmethod
    def defaults_revision_if_supplied(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("expected_defaults_revision cannot be null")
        return value


def create_router(runtime: PostgreSQLRuntime, auth: ConsoleAuth) -> APIRouter:
    router = APIRouter(
        prefix="/api/settings", dependencies=[Depends(auth.current_owner)]
    )

    def get_settings(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        before_id: Annotated[int | None, Query(ge=1)] = None,
    ) -> console_application.DeploymentSettingsPage:
        return console_application.deployment_settings(runtime, access=access, before_id=before_id)

    def save_settings(
        body: SaveSettings, access: Annotated[AccessRequest, Depends(auth.current_scope)]
    ) -> store.SettingsRevision:
        try:
            return console_application.save_deployment_settings(
                runtime,
                access=access,
                settings=body.settings,
                expected_revision=body.expected_revision,
                expected_defaults_revision=body.expected_defaults_revision,
                reason=body.reason,
            )
        except store.SettingsConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    router.add_api_route("", get_settings, methods=["GET"])
    router.add_api_route("", save_settings, methods=["PUT"])
    return router

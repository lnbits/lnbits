from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lnbits.core.crud.users import get_account
from lnbits.core.models.scheduler import ScheduleConfig
from lnbits.core.services.scheduler import (
    SCHEDULER_EXTENSION_PERMISSION,
    SCHEDULER_USER_PERMISSION,
    scheduler,
)
from lnbits.helpers import sha256s

from .registry import extension_api_method

if TYPE_CHECKING:
    from .host import ExtensionHostAPI


class ScheduleScopeRequest(BaseModel):
    scope: Literal["user", "extension"] = "user"

    model_config = ConfigDict(extra="forbid")


class ScheduleSetRequest(ScheduleConfig):
    scope: Literal["user", "extension"] = "user"

    @model_validator(mode="before")
    @classmethod
    def omit_empty_id(cls, values: dict) -> dict:
        # WIT represents an omitted ID as option<string> / None.
        if values.get("id") is None:
            values = {key: value for key, value in values.items() if key != "id"}
        return values


class ScheduleListRequest(ScheduleScopeRequest):
    limit: int = Field(default=100, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class ScheduleDeleteRequest(ScheduleScopeRequest):
    id: str = Field(..., min_length=1, max_length=128)


class ScheduleResponse(BaseModel):
    schedule_json: str


class ScheduleListResponse(BaseModel):
    schedules_json: str


class ScheduleDeleteResponse(BaseModel):
    deleted: bool


class ExtensionSchedulerAPI:
    def __init__(self, api: ExtensionHostAPI):
        self.api = api

    @extension_api_method(
        method_id="scheduler.set",
        namespace="scheduler",
        name="Save schedule",
        host_interface="scheduler",
        host_name="set_schedule",
        sdk_name="set",
        description=(
            "Create or update a five-field cron job. "
            "User scope requires scheduler.user; "
            "extension scope requires scheduler.extension and an administrator. "
            "The handler, cron expression and timezone must match an "
            "admin-approved schedule policy. The handler must be an event export. "
            "User jobs are limited per handler by the approved max_jobs_per_user "
            "(default 10), including paused jobs. Omit the ID to create a user job; "
            "reuse its ID to update it. A job's handler cannot change."
        ),
    )
    async def set(self, request: ScheduleSetRequest) -> ScheduleResponse:
        owner = await self._owner(request.scope)
        self.api.require_permission(
            SCHEDULER_USER_PERMISSION if owner else SCHEDULER_EXTENSION_PERMISSION
        )
        job_id = request.id
        if owner is None:
            # Shared jobs retain their stable IDs, including automatic schedules.
            job_id = sha256s(
                json.dumps([self.api.extension_id, owner, request.handler])
            )
            if "id" in request.model_fields_set and request.id != job_id:
                raise ValueError("Schedule ID does not match this handler and owner.")
        elif re.fullmatch(r"[0-9a-f]{64}", job_id):
            # IDs are global: reserve shared hashes across all handlers/extensions.
            raise ValueError("Schedule ID is reserved for extension-wide schedules.")
        job = await scheduler.save(
            f"extension:{self.api.extension_id}",
            ScheduleConfig.model_validate(
                {**request.model_dump(exclude={"scope"}), "id": job_id}
            ),
            user_id=owner,
        )
        return ScheduleResponse(schedule_json=json.dumps(job.public_data()))

    @extension_api_method(
        method_id="scheduler.list",
        namespace="scheduler",
        name="List schedules",
        host_interface="scheduler",
        host_name="list_schedules",
        sdk_name="list",
        description="List user-owned jobs, or shared jobs for an administrator.",
    )
    async def list(self, request: ScheduleListRequest) -> ScheduleListResponse:
        owner = await self._owner(request.scope)
        page = await scheduler.list_paginated(
            f"extension:{self.api.extension_id}",
            user_id=owner,
            limit=request.limit,
            offset=request.offset,
        )
        return ScheduleListResponse(
            schedules_json=json.dumps([j.public_data() for j in page.data])
        )

    @extension_api_method(
        method_id="scheduler.delete",
        namespace="scheduler",
        name="Delete schedule",
        host_interface="scheduler",
        host_name="delete_schedule",
        sdk_name="delete",
        description="Delete an owned, idle schedule. Pause running jobs first.",
    )
    async def delete(self, request: ScheduleDeleteRequest) -> ScheduleDeleteResponse:
        owner = await self._owner(request.scope)
        deleted = await scheduler.delete(
            f"extension:{self.api.extension_id}", request.id, user_id=owner
        )
        return ScheduleDeleteResponse(deleted=deleted)

    async def _owner(self, scope: str) -> str | None:
        if self._is_shared_schedule_admin_request(scope):
            return None
        # A scheduled callback must not impersonate an interactive user, even if
        # it has that user's storage/notification context.
        if self.api.context != "user" or not self.api.user_id:
            raise PermissionError(
                "Managing schedules requires an authenticated request."
            )
        account = await get_account(self.api.user_id)
        if not account or not account.activated:
            raise PermissionError("Schedule owner is not active.")
        if scope == "extension":
            if not account.is_admin:
                raise PermissionError(
                    "Extension-wide schedules require an administrator."
                )
            return None
        return self.api.user_id

    def _is_shared_schedule_admin_request(self, scope: str) -> bool:
        return (
            scope == "extension"
            and self.api.context == "admin"
            and self.api.owner_id == f"extension:{self.api.extension_id}"
        )

from typing import Any, Literal

from pydantic import BaseModel, Field

from frigate.config import GenAIProviderEnum


class AppConfigSetBody(BaseModel):
    requires_restart: int = 1
    update_topic: str | None = None
    config_data: dict[str, Any] | None = None
    skip_save: bool = False
    # paths rewritten whole, so a map saves in the order sent
    replace_paths: list[str] = Field(default_factory=list)


class GenAIProbeBody(BaseModel):
    provider: GenAIProviderEnum
    name: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    provider_options: dict[str, Any] = Field(default_factory=dict)


class AppPutPasswordBody(BaseModel):
    password: str
    old_password: str | None = None


class AppPostUsersBody(BaseModel):
    username: str
    password: str
    role: str | None = "viewer"


class AppPostLoginBody(BaseModel):
    user: str
    password: str


class AppPutRoleBody(BaseModel):
    role: str


class NativeProbeBody(BaseModel):
    provider: Literal["isapi", "hcnetsdk"]
    host: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9.-]+$")
    port: int = Field(ge=1, le=65535)
    user: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256, repr=False)
    channel: int = Field(default=1, ge=1, le=65535)
    sdk_local: bool = False
    https: bool = False


class CameraSetBody(BaseModel):
    value: str = Field(..., description="The value to set for the feature")


class MediaSyncBody(BaseModel):
    dry_run: bool = Field(
        default=True, description="If True, only report orphans without deleting them"
    )
    media_types: list[str] = Field(
        default=["all"],
        description="Types of media to sync: 'all', 'event_snapshots', 'event_thumbnails', 'review_thumbnails', 'previews', 'exports', 'recordings'",
    )
    force: bool = Field(
        default=False, description="If True, bypass safety threshold checks"
    )
    verbose: bool = Field(
        default=False,
        description="If True, write full orphan file list to disk",
    )

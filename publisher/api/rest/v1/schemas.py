# SPDX-License-Identifier: GPL-3.0-only

import datetime
import uuid
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from publisher.models.credential import MAX_USERNAME_LENGTH
from publisher.models.token_stats import TokenEvent
from publisher.publications import PublishContentRequest
from relaysms_adapter_sdk.manifest import FieldType

USERNAME_FIELD = Field(
    None, description="Username, or null for the CLI or a deleted credential."
)


class PlatformManifest(BaseModel):
    display_name: str
    name: str
    proto_id: int = Field(..., description="0 = oauth2, 1 = pnba")
    cat_id: int = Field(..., description="0 = email, 1 = message, 2 = text, 3 = bridge")
    auth_provider: str | None = None
    supports_offline_first: bool | None = None
    icon_svg: str | None = None
    icon_png: str | None = None


class GatewayClientManifest(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    msisdn: str = Field(..., description="Phone number in E.164 format")
    country: str
    operator: str
    operator_code: str = Field(..., description="PLMN code (MCC + MNC)")
    protocols: list[str] = Field(..., description="How clients reach this server")


class OAuthClientMetadata(BaseModel):
    client_id: str
    redirect_uris: list[str]
    client_name: str
    client_uri: str
    scope: str
    # Defaults for every atproto web client, used when the adapter's settings omit them.
    dpop_bound_access_tokens: bool = True
    application_type: str = "web"
    grant_types: list[str] = ["authorization_code", "refresh_token"]
    response_types: list[str] = ["code"]
    token_endpoint_auth_method: str = "none"


class ServerStaticPublicKey(BaseModel):
    key_id: int = Field(..., description="0-255")
    public_key: str = Field(..., description="Base64url-encoded X25519 public key")


class PublishRestContentRequest(PublishContentRequest):
    tag: str | None = Field(
        None,
        description="Shared secret for offline payloads, if the server sets one.",
    )


class PublishContentResponse(BaseModel):
    message: str | None = None
    error: str | None = Field(
        default=None,
        description="Always null here. Errors come back with an error status.",
    )


class PublicationStat(BaseModel):
    id: int
    platform_name: str | None = None
    protocol: str | None = None
    status: str = Field(
        ...,
        description="published, failed or rejected (refused by the offline "
        "publishing settings).",
    )
    country_code: str | None = None
    failure_reason: str | None = Field(
        None,
        description="Why it failed or was rejected, as a short code such as "
        "payload_malformed or offline_tag_invalid.",
    )
    trace_id: str | None = Field(
        None, description="OpenTelemetry trace ID, if the attempt's trace was sampled."
    )
    trace_url: str | None = Field(
        None, description="Link to the trace, if the server has trace links set up."
    )
    trace_logs_url: str | None = Field(
        None,
        description="Link to the trace's logs, if the server has log links set up.",
    )
    created_at: datetime.datetime


class PageLinks(BaseModel):
    next: str | None = Field(
        None, description="URL of the next (older) page, or null on the last page."
    )
    prev: str | None = Field(
        None, description="URL of the previous (newer) page, or null on the first page."
    )


class PublicationStatsPage(PageLinks):
    data: list[PublicationStat]


class StatsGroupBy(StrEnum):
    status = "status"
    platform_name = "platform_name"
    protocol = "protocol"
    country_code = "country_code"
    failure_reason = "failure_reason"


class StatsInterval(StrEnum):
    day = "day"
    week = "week"
    month = "month"
    year = "year"


class StatsSummaryGroup(BaseModel):
    """group_by column values plus their count."""

    model_config = ConfigDict(extra="allow")
    count: int


class StatsSummary(BaseModel):
    since: datetime.datetime
    until: datetime.datetime
    interval: StatsInterval | None = None
    total: int
    groups: list[StatsSummaryGroup]


class TokenStat(BaseModel):
    id: int
    platform_name: str
    protocol: str = Field(..., description="Such as oauth2")
    event: TokenEvent = Field(
        ...,
        description="linked (token stored), revoked (removed by its owner) or "
        "expired (deleted after going unused).",
    )
    created_at: datetime.datetime


class TokenStatsPage(PageLinks):
    data: list[TokenStat]


class TokenStatsGroupBy(StrEnum):
    event = "event"
    platform_name = "platform_name"
    protocol = "protocol"


class LinkedTokensGroup(BaseModel):
    platform_name: str
    protocol: str = Field(..., description="Such as oauth2")
    linked: int = Field(..., description="Tokens stored now.")
    active: int = Field(..., description="Of those, used since active_since.")


class LinkedTokens(BaseModel):
    active_since: datetime.datetime
    linked: int
    active: int
    groups: list[LinkedTokensGroup]


class LoginRequest(BaseModel):
    username: str = Field(..., max_length=MAX_USERNAME_LENGTH)
    password: str = Field(..., max_length=256)


class CurrentCredential(BaseModel):
    username: str
    scopes: list[str]
    administrator: bool = Field(..., description="Holds every scope.")
    auth_method: Literal["session", "basic"]
    expires_at: datetime.datetime | None = Field(
        None, description="Session expiry (session auth only)."
    )


class CredentialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(..., max_length=MAX_USERNAME_LENGTH)
    scopes: list[str] = Field(..., min_length=1, max_length=32)


class CredentialUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scopes: list[str] | None = Field(None, min_length=1, max_length=32)
    active: bool | None = None


class CredentialInfo(BaseModel):
    username: str
    active: bool
    scopes: list[str]
    administrator: bool = Field(..., description="Holds every scope.")
    created_at: datetime.datetime
    last_login_at: datetime.datetime | None = None
    active_sessions: int


class CredentialWithPassword(CredentialInfo):
    password: str = Field(..., description="Shown only in this response.")


class AuditEventInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    occurred_at: datetime.datetime
    actor: str | None = Field(
        None,
        validation_alias="actor_username",
        description="Username at the time, or null for the CLI or a failed login.",
    )
    action: str = Field(..., description="e.g. creds.update")
    target: str | None = Field(
        None,
        validation_alias="target_label",
        description="Target's name at the time.",
    )
    outcome: str = Field(..., description="success, denied or failed.")
    details: dict[str, Any] | None = None


class AuditEventPage(PageLinks):
    data: list[AuditEventInfo]


class PlatformAdapterInfo(PlatformManifest):
    id: str
    source_url: str
    tag: str | None = Field(
        None,
        description="Null for an adapter registered before tags were recorded, "
        "until its first update.",
    )
    commit: str
    enabled: bool
    configured: bool = Field(
        ..., description="Every required setting has a value. See its config."
    )
    created_at: datetime.datetime
    created_by: str | None = USERNAME_FIELD
    updated_at: datetime.datetime
    updated_by: str | None = USERNAME_FIELD


class PlatformAdapterUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


Protocol = Annotated[str, Field(min_length=1, max_length=32)]


class GatewayClientInfo(GatewayClientManifest):
    id: uuid.UUID
    enabled: bool
    created_at: datetime.datetime
    created_by: str | None = USERNAME_FIELD
    updated_at: datetime.datetime
    updated_by: str | None = USERNAME_FIELD


class GatewayClientCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    msisdn: str = Field(..., max_length=20, description="Phone number in E.164 format")
    protocols: list[Protocol] = Field(..., min_length=1, max_length=8)
    country: str | None = Field(
        None, max_length=100, description="Resolved from the MSISDN when omitted."
    )
    operator: str | None = Field(
        None, max_length=100, description="Resolved from the MSISDN when omitted."
    )
    operator_code: str | None = Field(
        None,
        max_length=6,
        description="PLMN code (MCC + MNC). Resolved from the MSISDN when omitted.",
    )


class GatewayClientUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    country: str | None = Field(None, min_length=1, max_length=100)
    operator: str | None = Field(None, min_length=1, max_length=100)
    operator_code: str | None = Field(None, max_length=6)
    protocols: list[Protocol] | None = Field(None, min_length=1, max_length=8)
    enabled: bool | None = Field(None, description="Disabled clients aren't listed.")


class GatewayClientCandidate(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    operator_code: str = Field(..., description="PLMN code (MCC + MNC)")
    network: str = Field(..., description="Name in the bundled MCC/MNC table")


class GatewayClientSuggestion(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    msisdn: str
    country: str | None = None
    iso: str | None = Field(None, description="ISO 3166-1 alpha-2, lowercase")
    country_code: str | None = Field(None, description="Country calling code")
    operator: str | None = Field(None, description="Carrier name for the number")
    operator_code: str | None = Field(
        None, description="Set only when every candidate has the same PLMN code."
    )
    match: Literal["carrier", "region", "none"] = Field(
        ...,
        description="carrier: candidates match the number's carrier. region: "
        "every operator in its country. none: the number couldn't be placed.",
    )
    candidates: list[GatewayClientCandidate] = Field(
        ..., description="Best matches first."
    )


TAG_FIELD = Field(
    None,
    max_length=100,
    description="A version tag such as v1.2.0. Defaults to the newest one.",
)


class AdapterInstall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_url: str = Field(
        ...,
        max_length=255,
        description="https://github.com/<org>/<repo>, an org in PLATFORMS_GITHUB_ORGS.",
    )
    tag: str | None = TAG_FIELD


class AdapterUpgrade(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str | None = TAG_FIELD


class AdapterField(BaseModel):
    name: str
    type: FieldType
    required: bool
    secret: bool = Field(..., description="Write-only: its value is never returned.")
    description: str | None


class AdapterSetting(AdapterField):
    value: Any = Field(None, description="Null for a secret or an unset setting.")
    is_set: bool


class AdapterConfig(BaseModel):
    settings: list[AdapterSetting]
    setup: list[AdapterField] = Field(
        ..., description="Inputs POST .../setup takes, or empty if it has no setup."
    )


class AdapterConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: dict[str, Any] = Field(
        ..., description="Settings to change. Others are kept, and null removes one."
    )


class AdapterSetup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inputs: dict[str, Any] = Field(
        ..., description="A file input is the file's text, at most 64 KB."
    )


class AdapterJobInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    adapter_id: str
    action: str = Field(..., description="install or update")
    tag: str | None = Field(None, description="Requested, then the one installed.")
    from_commit: str | None = None
    to_commit: str | None = None
    state: str = Field(..., description="queued, running, succeeded or failed")
    log: str = Field(..., description="The end of the git and pip output.")
    created_at: datetime.datetime
    finished_at: datetime.datetime | None = None

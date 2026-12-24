import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lnbits.settings import PublicSettings, UserUISettings


@dataclass(frozen=True)
class ExtensionAPIMethodExport:
    method_id: str
    namespace: str
    name: str
    host_interface: str
    host_name: str
    sdk_name: str
    description: str
    required_permission: str | None = None
    require_auth: bool = True


@dataclass(frozen=True)
class ExtensionAPIMethod:
    method_id: str
    namespace: str
    name: str
    python_name: str
    host_interface: str
    host_name: str
    sdk_name: str
    description: str
    request_model: type[BaseModel]
    response_model: type[BaseModel]
    required_permission: str | None = None
    require_auth: bool = True

    @property
    def sdk_qualified_name(self) -> str:
        return f"{self.namespace}.{self.sdk_name}"


class EmptyRequest(BaseModel):
    pass


class SendUserNotificationRequest(BaseModel):
    type: Literal["email", "nostr", "telegram"]
    message: str = Field(..., min_length=1, max_length=4096)

    model_config = ConfigDict(extra="forbid")

    @field_validator("message")
    @classmethod
    def validate_message(cls, message: str) -> str:
        if not message.strip():
            raise ValueError("Notification message must contain text.")
        return message


class SendUserNotificationResponse(BaseModel):
    queued: bool = True


class StorageTransaction(BaseModel):
    tx_id: str


class StorageTransactionResponse(BaseModel):
    ok: bool = True


class StorageGetRequest(BaseModel):
    tx_id: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    id: str = Field(..., min_length=1, max_length=512)


class StorageGetResponse(BaseModel):
    data_json: str | None = None


class StorageSetRequest(BaseModel):
    tx_id: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def parse_data_json(cls, values: dict[str, Any]) -> dict[str, Any]:
        data_json = values.get("data_json")
        if data_json is not None and "data" not in values:
            values["data"] = json.loads(data_json)
        return values


class StorageSetResponse(BaseModel):
    ok: bool = True


class StorageAppendPublicRequest(BaseModel):
    tx_id: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    source_id: str = Field(..., min_length=1, max_length=512)
    data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def parse_data_json(cls, values: dict[str, Any]) -> dict[str, Any]:
        data_json = values.get("data_json")
        if data_json is not None and "data" not in values:
            values["data"] = json.loads(data_json)
        return values


class StorageAppendPublicResponse(BaseModel):
    id: str


class StoragePaginatedRequest(BaseModel):
    tx_id: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    filters: dict[str, Any] = Field(default_factory=dict)
    search: str | None = Field(None, max_length=256)
    search_fields: list[str] = Field(default_factory=list)
    sort_by: str | None = Field(None, min_length=1, max_length=128)
    descending: bool = False
    limit: int = Field(25, ge=0, le=1000)
    offset: int = Field(0, ge=0)

    @model_validator(mode="before")
    @classmethod
    def parse_json_fields(cls, values: dict[str, Any]) -> dict[str, Any]:
        filters_json = values.get("filters_json")
        if filters_json is not None and "filters" not in values:
            values["filters"] = json.loads(filters_json)

        search_fields_json = values.get("search_fields_json")
        if search_fields_json is not None and "search_fields" not in values:
            values["search_fields"] = json.loads(search_fields_json)

        if values.get("sort_by") == "":
            values["sort_by"] = None
        return values


class StoragePublicPaginatedRequest(StoragePaginatedRequest):
    source_id: str = Field(..., min_length=1, max_length=512)


class StoragePaginatedResponse(BaseModel):
    rows_json: str = "[]"
    total: int = 0


class WebsocketOpenRequest(BaseModel):
    url: str = Field(min_length=1, max_length=8192)
    name: str | None = Field(None, min_length=1, max_length=128)


class WebsocketOpenInternalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extension_id: str = Field(min_length=1, max_length=128)
    name: str | None = Field(None, min_length=1, max_length=128)


class WebsocketOpenInternalResponse(BaseModel):
    connection_id: str | None = None
    error: str | None = None


class WebsocketConnectionId(BaseModel):
    connection_id: str


class WebsocketSendRequest(WebsocketConnectionId):
    text: str


class WebsocketCloseResponse(BaseModel):
    closed: bool = True


class WebsocketPublishRequest(BaseModel):
    item_id: str = Field(..., min_length=1, max_length=128)
    data: Any = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def parse_data_json(cls, values: dict[str, Any]) -> dict[str, Any]:
        data_json = values.get("data_json")
        if data_json is not None and "data" not in values:
            values["data"] = json.loads(data_json)
        return values

    @field_validator("data")
    @classmethod
    def validate_data_size(cls, data):
        try:
            encoded = json.dumps(data, separators=(",", ":"))
        except TypeError as exc:
            raise ValueError("websocket data must be JSON serializable.") from exc
        if len(encoded.encode()) > 65536:
            raise ValueError("websocket data must not exceed 65536 bytes.")
        return data

    @property
    def data_json(self) -> str:
        return json.dumps(self.data, separators=(",", ":"))


class WebsocketPublishResponse(BaseModel):
    sent: bool = True


class StorageDeleteRequest(BaseModel):
    tx_id: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    id: str = Field(..., min_length=1, max_length=512)


class StorageDeleteResponse(BaseModel):
    ok: bool = True


class InvoiceDescriptionHash(BaseModel):
    """Optional BOLT11 description hash, e.g. for LNURL-pay metadata."""

    description_hash: str | None = Field(
        default=None,
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-fA-F]+$",
        description="Hex SHA-256 committed to instead of the memo.",
    )
    unhashed_description: str | None = Field(
        default=None,
        max_length=16384,
        description="Hex bytes whose SHA-256 becomes the description hash.",
    )

    @field_validator("description_hash", "unhashed_description")
    @classmethod
    def validate_hex(cls, value):
        if value is None:
            return None
        try:
            bytes.fromhex(value)
        except ValueError as exc:
            raise ValueError("must be a hex string.") from exc
        return value.lower()

    @model_validator(mode="after")
    def validate_single_description_hash(self):
        if self.description_hash and self.unhashed_description:
            raise ValueError(
                "Set either description_hash or unhashed_description, not both."
            )
        return self


class CreateWalletRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)

    model_config = ConfigDict(extra="forbid")


class CreateWalletResponse(BaseModel):
    wallet_id: str


class GetLightningAddressRequest(BaseModel):
    wallet_id: str = Field(..., min_length=1, max_length=128)


class GetLightningAddressResponse(BaseModel):
    lightning_address: str | None


_InvoiceExpiry = Annotated[
    int | None,
    Field(
        strict=True,
        ge=60,
        le=7 * 24 * 60 * 60,
        description="Invoice lifetime in seconds. Defaults to the instance setting.",
    ),
]


class CreateInvoiceRequest(InvoiceDescriptionHash):
    wallet_id: str = Field(..., min_length=1, max_length=128)
    amount: float = Field(..., gt=0)
    currency: str = Field(default="sat", min_length=1, max_length=8)
    memo: str = Field(..., max_length=512)
    tag: str = Field(..., min_length=1, max_length=64)
    extra: dict[str, str] = Field(default_factory=dict)
    expiry: _InvoiceExpiry = None


class CreateInvoicePublicRequest(InvoiceDescriptionHash):
    source_id: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="The source ID (entry id) of the wallet to create the invoice for.",
    )
    amount: float = Field(..., gt=0)
    currency: str = Field(..., min_length=1, max_length=8)
    memo: str = Field(default="", max_length=512)
    extra: dict[str, Any] = Field(default_factory=dict)
    expiry: _InvoiceExpiry = None

    @field_validator("extra")
    @classmethod
    def validate_extra_size(cls, extra):
        try:
            encoded = json.dumps(extra, separators=(",", ":"))
        except TypeError as exc:
            raise ValueError("extra must be JSON serializable.") from exc
        if len(encoded.encode()) > 4096:
            raise ValueError("extra must not exceed 4096 bytes.")
        return extra


class CreateInvoiceResponse(BaseModel):
    payment_hash: str
    payment_request: str
    checking_id: str


class InvoiceStatusRequest(BaseModel):
    payment_hash: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    source_id: str = Field(..., min_length=1, max_length=512)


class InvoiceStatusResponse(BaseModel):
    paid: bool
    pending: bool
    failed: bool
    amount_msat: int


class RecordCashPaymentRequest(BaseModel):
    wallet_id: str = Field(..., min_length=1, max_length=128)
    amount: float = Field(..., strict=True, gt=0, allow_inf_nan=False)
    currency: str = Field(..., pattern=r"^[A-Z]{3}$")
    memo: str | None = Field(None, max_length=640)

    model_config = ConfigDict(extra="forbid")


class RecordCashPaymentResponse(BaseModel):
    payment_hash: str
    status: str


class CreateFiatInvoicePublicRequest(BaseModel):
    source_id: str = Field(..., min_length=1, max_length=512)
    amount: float = Field(..., gt=0, allow_inf_nan=False)
    currency: str = Field(..., pattern=r"^[A-Z]{3}$")
    memo: str = Field(default="", max_length=512)


class CreateFiatInvoiceResponse(BaseModel):
    payment_hash: str
    payment_request: str
    amount_msat: int
    fiat_provider: str


class ListFiatProvidersResponse(BaseModel):
    providers: list[str]


class ListUserWalletsRequest(BaseModel):
    wallet_type: Literal["lightning", "lightning-shared", "onchain", "fiat"] | None = (
        None
    )


class UserWalletSummary(BaseModel):
    id: str
    name: str
    currency: str | None = None
    wallet_type: str = "lightning"
    onchain_network: str | None = None
    receiving_ready: bool = False


class ListUserWalletsResponse(BaseModel):
    wallets: list[UserWalletSummary] = Field(default_factory=list)


class WalletBalanceRequest(BaseModel):
    wallet_id: str = Field(..., min_length=1, max_length=128)


class WalletBalanceResponse(BaseModel):
    wallet_id: str
    name: str
    currency: str | None = None
    balance_msat: int
    balance_sat: int
    withdrawable_msat: int
    withdrawable_sat: int
    fee_reserve_msat: int
    fee_reserve_sat: int
    can_send_payments: bool


class ListPaymentsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    wallet_id: str = Field(min_length=1, max_length=128)
    limit: int | None = Field(None, ge=1, le=100)
    cursor: str | None = Field(None, pattern=r"^[0-9]{1,10}$")
    from_: int | None = Field(None, alias="from", ge=0, le=2**32 - 1)
    to: int | None = Field(None, ge=0, le=2**32 - 1)
    direction: Literal["incoming", "outgoing", "both"] | None = None
    status: Literal["success", "pending", "failed"] | None = None
    tag: str | None = Field(None, max_length=256)

    @model_validator(mode="after")
    def validate_range(self) -> "ListPaymentsRequest":
        if self.from_ is not None and self.to is not None and self.from_ > self.to:
            raise ValueError("Payment start time must not exceed end time.")
        return self


class WalletPaymentSummary(BaseModel):
    # Host responses convert top-level names to camel case. Match them inside items.
    model_config = ConfigDict(serialize_by_alias=True)

    payment_hash: str = Field(serialization_alias="paymentHash")
    amount_msat: int = Field(
        serialization_alias="amountMsat", json_schema_extra={"format": "int64"}
    )
    fee_msat: int = Field(
        serialization_alias="feeMsat", json_schema_extra={"format": "uint64"}
    )
    status: str
    timestamp: int
    memo: str | None
    tag: str | None


class ListPaymentsResponse(BaseModel):
    items: list[WalletPaymentSummary]
    next_cursor: str | None


class RefreshPaymentRequest(BaseModel):
    wallet_id: str = Field(..., min_length=1, max_length=128)
    checking_id: str = Field(..., min_length=1, max_length=512)

    model_config = ConfigDict(extra="forbid")


class RefreshPaymentResponse(BaseModel):
    checking_id: str
    payment_hash: str
    status: str
    amount_msat: int
    fee_msat: int
    pending: bool
    success: bool


class PayInvoiceRequest(BaseModel):
    wallet_id: str = Field(..., min_length=1, max_length=128)
    payment_request: str = Field(..., min_length=1, max_length=8192)
    max_sat: int | None = Field(None, gt=0)
    description: str = Field("", max_length=512)
    extra: dict[str, str] = Field(default_factory=dict)


class PayLnurlRequest(BaseModel):
    wallet_id: str = Field(..., min_length=1, max_length=128)
    lnurl: str = Field(..., min_length=1, max_length=2048)
    amount: float = Field(..., gt=0)
    currency: str = Field("sat", min_length=1, max_length=8)
    comment: str | None = Field(None, max_length=512)
    description: str = Field("", max_length=512)
    max_sat: int | None = Field(None, gt=0)
    extra: dict[str, str] = Field(default_factory=dict)
    fetch_only: bool = False


class PayInvoiceResponse(BaseModel):
    ok: bool = True
    error: str | None = None
    checking_id: str | None = None
    payment_hash: str | None = None
    status: str | None = None
    amount_msat: int = 0
    fee_msat: int = 0
    pending: bool = False
    success: bool = False
    payment_request: str | None = None


class HttpRequest(BaseModel):
    method: Literal["DELETE", "GET", "HEAD", "PATCH", "POST", "PUT"] = "GET"
    url: str = Field(..., min_length=1, max_length=2048)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = Field(None, max_length=65536)
    response_encoding: Literal["text", "base64"] | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_method(cls, values: dict[str, Any]) -> dict[str, Any]:
        method = values.get("method")
        if isinstance(method, str):
            values["method"] = method.upper()
        return values

    @field_validator("headers")
    @classmethod
    def validate_headers_size(cls, headers):
        if len(headers) > 32:
            raise ValueError("headers must not contain more than 32 entries.")
        for key, value in headers.items():
            if len(key) > 128 or len(value) > 4096:
                raise ValueError("headers are too large.")
        return headers


class HttpResponse(BaseModel):
    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    body: str = ""


class ExtensionApiRequest(BaseModel):
    extension_id: str = Field(..., min_length=1, max_length=128)
    method: Literal["DELETE", "GET", "HEAD", "PATCH", "POST", "PUT"] = "GET"
    path: str = Field(..., min_length=1, max_length=2048)
    body: str | None = Field(None, max_length=65536)

    @model_validator(mode="before")
    @classmethod
    def normalize_method(cls, values: dict[str, Any]) -> dict[str, Any]:
        method = values.get("method")
        if isinstance(method, str):
            values["method"] = method.upper()
        return values


_Millisatoshis = Annotated[
    int, Field(strict=True, ge=0, le=2**64 - 1, json_schema_extra={"format": "uint64"})
]


class FeeReserveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_msat: _Millisatoshis


class FeeReserveResponse(BaseModel):
    fee_reserve_msat: _Millisatoshis


class CurrencyListResponse(BaseModel):
    currencies: list[str] = Field(default_factory=list)


class CurrencyRateRequest(BaseModel):
    currency: str = Field(..., min_length=1, max_length=8)


class CurrencyRateResponse(BaseModel):
    rate: float
    price: float


class CurrencyConvertRequest(BaseModel):
    amount: float = Field(..., gt=0)
    from_currency: str = Field(..., alias="from", min_length=1, max_length=8)
    to: str = Field(..., min_length=1, max_length=256)

    model_config = ConfigDict(populate_by_name=True)


class CurrencyConvertResponse(BaseModel):
    amounts: list[tuple[str, float]] = Field(default_factory=list)


class FiatToSatsRequest(BaseModel):
    amount: float = Field(..., gt=0)
    currency: str = Field(..., min_length=1, max_length=8)


class FiatToSatsResponse(BaseModel):
    amount_sat: int


class SatsToFiatRequest(BaseModel):
    amount: float = Field(..., gt=0)
    currency: str = Field(..., min_length=1, max_length=8)


class SatsToFiatResponse(BaseModel):
    amount: float


class LnurlResolveRequest(BaseModel):
    lnurl: str = Field(..., min_length=1, max_length=2048)


class LnurlResolveResponse(BaseModel):
    lnurl: str
    domain: str | None = None
    description: str = ""
    min_sendable_msat: int
    max_sendable_msat: int
    comment_allowed: int = 0
    fixed: bool = False
    image: str | None = None
    metadata_json: str = "[]"


class ServerHealthResponse(BaseModel):
    server_time: int
    up_time: str


class Bolt11Request(BaseModel):
    bolt11: str = Field(..., min_length=1, max_length=8192)


class DecodeInvoiceResponse(BaseModel):
    valid: bool = True
    payment_hash: str | None = None
    amount_msat: int | None = None
    expiry: int | None = None
    expires_at: int | None = None
    memo: str | None = None


class ValidateInvoiceResponse(BaseModel):
    valid: bool
    error: str | None = None


class InvoicePaymentHashResponse(BaseModel):
    payment_hash: str


class InvoiceAmountMsatResponse(BaseModel):
    amount_msat: int | None = None


class InvoiceExpiryResponse(BaseModel):
    expires_at: int | None = None


class InvoiceMemoResponse(BaseModel):
    memo: str | None = None


class VerifyPreimageRequest(BaseModel):
    preimage: str = Field(..., min_length=64, max_length=64)
    payment_hash: str = Field(..., min_length=64, max_length=64)


class VerifyPreimageResponse(BaseModel):
    valid: bool


class RandomSecretAndHashRequest(BaseModel):
    length: int = Field(32, ge=16, le=64)


class RandomSecretAndHashResponse(BaseModel):
    secret: str
    hash: str


class RandomIdRequest(BaseModel):
    prefix: str = Field(..., min_length=1, max_length=32)


class RandomIdResponse(BaseModel):
    id: str


class NowResponse(BaseModel):
    timestamp: int


class SystemSettingsResponse(PublicSettings):
    user_ui: UserUISettings | None = Field(default=None, alias="userUi")


class LogRequest(BaseModel):
    level: Literal["debug", "info", "warning", "error"] = "info"
    message: str = Field(..., min_length=1, max_length=2048)


class LogResponse(BaseModel):
    ok: bool = True

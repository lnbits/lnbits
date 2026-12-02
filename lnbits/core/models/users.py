from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from bcrypt import checkpw, gensalt, hashpw
from fastapi import Query
from pydantic import BaseModel, Field, field_validator

from lnbits.core.models.misc import SimpleItem
from lnbits.db import FilterModel
from lnbits.helpers import (
    is_valid_email_address,
    is_valid_external_id,
    is_valid_label,
    is_valid_pubkey,
    is_valid_username,
)
from lnbits.settings import settings
from lnbits.utils.nostr import normalize_public_key

from .wallets import Wallet


class UserNotifications(BaseModel):
    nostr_identifier: str | None = None
    telegram_chat_id: str | None = None
    email_address: str | None = None
    excluded_wallets: list[str] = []
    outgoing_payments_sats: int = 0
    incoming_payments_sats: int = 0


class WalletInviteRequest(BaseModel):
    request_id: str
    from_user_name: str | None = None
    to_wallet_id: str
    to_wallet_name: str


class UserLabel(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9 ._-]{1,100}$")
    description: str | None = Field(default=None, max_length=250)
    color: str | None = Field(
        default=None, pattern=r"^#[0-9A-Fa-f]{6}$"
    )  # e.g., "#RRGGBB"


class UserExtra(BaseModel):
    email_verified: bool | None = False
    first_name: str | None = None
    last_name: str | None = None
    display_name: str | None = None
    picture: str | None = None
    # Auth provider, possible values:
    # - "env": the user was created automatically by the system
    # - "lnbits": the user was created via register form (username/pass or user_id only)
    # - "google | github | ...": the user was created using an SSO provider
    provider: str | None = "lnbits"  # auth provider

    # how many wallets are shown in the user interface
    visible_wallet_count: int | None = 10

    notifications: UserNotifications = UserNotifications()

    wallet_invite_requests: list[WalletInviteRequest] = []

    labels: list[UserLabel] = []

    def add_wallet_invite_request(
        self,
        request_id: str,
        to_wallet_id: str,
        to_wallet_name: str,
        from_user_name: str | None = None,
    ) -> WalletInviteRequest:
        self.remove_wallet_invite_request(request_id)
        invite = WalletInviteRequest(
            request_id=request_id,
            from_user_name=from_user_name,
            to_wallet_id=to_wallet_id,
            to_wallet_name=to_wallet_name,
        )
        self.wallet_invite_requests.append(invite)
        return invite

    def find_wallet_invite_request(self, request_id: str) -> WalletInviteRequest | None:
        for invite in self.wallet_invite_requests:
            if invite.request_id == request_id:
                return invite
        return None

    def validate_labels(self):
        seen_labels = set()
        for label in self.labels:
            if not label.name:
                raise ValueError("Label name cannot be empty.")
            # apply the same rule for labels as for usernames
            if not is_valid_label(label.name):
                raise ValueError(f"Invalid label name: {label.name}")
            if label.name in seen_labels:
                raise ValueError(f"Duplicate label name: {label.name}")
            seen_labels.add(label.name)

    def remove_wallet_invite_request(
        self,
        request_id: str,
    ):
        self.wallet_invite_requests = [
            invite
            for invite in self.wallet_invite_requests
            if invite.request_id != request_id
        ]


class EndpointAccess(BaseModel):
    path: str
    name: str
    read: bool = False
    write: bool = False

    def supports_method(self, method: str) -> bool:
        # all http methods
        if method in ["GET", "OPTIONS", "HEAD"]:
            return self.read
        if method in ["POST", "PUT", "PATCH", "DELETE"]:
            return self.write
        return False


class AccessControlList(BaseModel):
    id: str
    name: str
    endpoints: list[EndpointAccess] = []
    token_id_list: list[SimpleItem] = []

    def get_endpoint(self, path: str) -> EndpointAccess | None:
        for e in self.endpoints:
            if e.path == path:
                return e
        return None

    def get_token_by_id(self, token_id: str) -> SimpleItem | None:
        for t in self.token_id_list:
            if t.id == token_id:
                return t
        return None

    def delete_token_by_id(self, token_id: str):
        self.token_id_list = [t for t in self.token_id_list if t.id != token_id]


class UserAcls(BaseModel):
    id: str
    access_control_list: list[AccessControlList] = []
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def get_acl_by_id(self, acl_id: str) -> AccessControlList | None:
        for acl in self.access_control_list:
            if acl.id == acl_id:
                return acl
        return None

    def delete_acl_by_id(self, acl_id: str):
        self.access_control_list = [
            acl for acl in self.access_control_list if acl.id != acl_id
        ]

    def get_acl_by_token_id(self, token_id: str) -> AccessControlList | None:
        for acl in self.access_control_list:
            if acl.get_token_by_id(token_id):
                return acl
        return None


class AccountId(BaseModel):
    id: str

    @property
    def is_admin_id(self) -> bool:
        return settings.is_admin_user(self.id)


class Account(AccountId):
    activated: bool = True
    external_id: str | None = None  # for external account linking
    username: str | None = None
    password_hash: str | None = None
    pubkey: str | None = None
    email: str | None = None
    extra: UserExtra = UserExtra()
    ui_customization: dict = Field(default_factory=dict)

    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    is_super_user: bool = Field(default=False, json_schema_extra={"no_database": True})
    is_admin: bool = Field(default=False, json_schema_extra={"no_database": True})
    fiat_providers: list[str] = Field(
        default=[], json_schema_extra={"no_database": True}
    )

    def __init__(self, **data):
        super().__init__(**data)
        self.is_super_user = settings.is_super_user(self.id)
        self.is_admin = settings.is_admin_user(self.id)
        self.fiat_providers = settings.get_fiat_providers_for_user(self.id)

    @property
    def has_password(self) -> bool:
        return self.password_hash is not None

    def hash_password(self, password: str) -> str:
        """sets and returns the hashed password"""
        salt = gensalt()
        hashed_pw = hashpw(password.encode(), salt)
        if not hashed_pw:
            raise ValueError("Password hashing failed.")
        self.password_hash = hashed_pw.decode()
        return self.password_hash

    def verify_password(self, password: str) -> bool:
        """returns True if the password matches the hash"""
        if not self.password_hash:
            return False
        return checkpw(password.encode(), self.password_hash.encode())

    def validate_fields(self):
        if self.username and not is_valid_username(self.username):
            raise ValueError("Invalid username.")
        if self.email and not is_valid_email_address(self.email):
            raise ValueError("Invalid email.")
        if self.pubkey and not is_valid_pubkey(normalize_public_key(self.pubkey)):
            raise ValueError("Invalid pubkey.")
        if self.external_id and not is_valid_external_id(self.external_id):
            raise ValueError(
                "Invalid external id. Max length is 256 characters. "
                "Space and newlines are not allowed."
            )
        user_uuid4 = UUID(hex=self.id, version=4)
        if user_uuid4.hex != self.id:
            raise ValueError("User ID is not valid UUID4 hex string.")

        self.extra.validate_labels()


class AccountOverview(Account):
    activated: bool = True
    transaction_count: int | None = 0
    wallet_count: int | None = 0
    balance_msat: int | None = 0
    last_payment: datetime | None = None


class AccountFilters(FilterModel):
    __search_fields__ = [
        "id",
        "email",
        "username",
        "pubkey",
        "external_id",
        "wallet_id",
    ]
    __sort_fields__ = [
        "id",
        "email",
        "username",
        "pubkey",
        "external_id",
        "created_at",
        "updated_at",
    ]

    id: str | None = None
    username: str | None = None
    email: str | None = None
    pubkey: str | None = None
    external_id: str | None = None
    wallet_id: str | None = None


class User(BaseModel):
    id: str
    activated: bool = True
    created_at: datetime
    updated_at: datetime
    email: str | None = None
    username: str | None = None
    pubkey: str | None = None
    external_id: str | None = None  # for external account linking
    extensions: list[str] = []
    wallets: list[Wallet] = []
    admin: bool = False
    super_user: bool = False
    fiat_providers: list[str] = []
    can_create_fiat_wallet: bool = False
    has_password: bool = False
    extra: UserExtra = UserExtra()
    ui_customization: dict = Field(default_factory=dict)

    @property
    def wallet_ids(self) -> list[str]:
        return [wallet.id for wallet in self.wallets]

    def get_wallet(self, wallet_id: str) -> Wallet | None:
        w = [wallet for wallet in self.wallets if wallet.id == wallet_id]
        return w[0] if w else None

    @classmethod
    def is_extension_for_user(cls, ext: str, user: str) -> bool:
        if ext not in settings.lnbits_admin_extensions:
            return True
        if user == settings.super_user:
            return True
        if user in settings.lnbits_admin_users:
            return True
        return False


class RegisterUser(BaseModel):
    email: str | None = Query(default=None)
    username: str = Query(default=..., min_length=2, max_length=20)
    password: str = Query(default=..., min_length=8, max_length=50)
    password_repeat: str = Query(default=..., min_length=8, max_length=50)
    invitation_code: str | None = Query(default=None, max_length=256)


class CreateUser(BaseModel):
    id: str | None = Query(default=None)
    email: str | None = Query(default=None)
    username: str | None = Query(default=None, min_length=2, max_length=20)
    password: str | None = Query(default=None, min_length=8, max_length=50)
    password_repeat: str | None = Query(default=None, min_length=8, max_length=50)
    pubkey: str | None = Query(default=None, max_length=64)
    external_id: str | None = Query(default=None, max_length=256)
    extensions: list[str] | None = None
    extra: UserExtra | None = None


class UpdateUser(BaseModel):
    user_id: str
    username: str | None = Query(default=..., min_length=2, max_length=20)
    extra: UserExtra | None = None


class UpdateUserPassword(BaseModel):
    user_id: str
    password_old: str | None = None
    password: str = Query(default=..., min_length=8, max_length=50)
    password_repeat: str = Query(default=..., min_length=8, max_length=50)
    username: str = Query(default=..., min_length=2, max_length=20)


class UpdateUserPubkey(BaseModel):
    user_id: str
    pubkey: str = Query(default=..., max_length=64)


class ResetUserPassword(BaseModel):
    reset_key: str
    password: str = Query(default=..., min_length=8, max_length=50)
    password_repeat: str = Query(default=..., min_length=8, max_length=50)


class UpdateSuperuserPassword(BaseModel):
    username: str = Query(default=..., min_length=2, max_length=20)
    password: str = Query(default=..., min_length=8, max_length=50)
    password_repeat: str = Query(default=..., min_length=8, max_length=50)
    first_install_token: str | None = Query(None)


class LoginUsr(BaseModel):
    usr: str


class LoginUsernamePassword(BaseModel):
    username: str
    password: str


class AccessTokenPayload(BaseModel):
    sub: str
    usr: str | None = None
    email: str | None = None
    auth_time: int | None = 0
    api_token_id: str | None = None
    purpose: str = "session"
    jti: str | None = None
    mfa_revision: str = ""
    mfa_policy: str = ""
    mfa_time: int = 0
    impersonated_by: str | None = None


class UpdateBalance(BaseModel):
    id: str
    amount: int
    memo: str | None = Field(default=None, max_length=639)

    @field_validator("memo")
    @classmethod
    def memo_max_bytes(cls, value: str | None) -> str | None:
        # bolt11 invoice descriptions are limited to 639 bytes
        if value and len(value.encode("utf-8")) > 639:
            raise ValueError("Memo cannot be longer than 639 bytes.")
        return value


class ApiTokenRequest(BaseModel):
    acl_id: str
    token_name: str
    password: str
    expiration_time_minutes: int


class ApiTokenResponse(BaseModel):
    id: str
    api_token: str


class UpdateAccessControlList(AccessControlList):
    password: str


class DeleteAccessControlList(BaseModel):
    id: str
    password: str


class DeleteTokenRequest(BaseModel):
    id: str
    acl_id: str
    password: str


class TwoFactorConfig(BaseModel):
    """Private persistence model; never embed in Account or User responses."""

    secret: str | None = None
    pending_secret: str | None = None
    pending_until: int = 0
    revision: str = ""
    last_step: int = -1
    recovery_hashes: list[str] = []
    recovery_saved: bool = False
    failures: int = 0
    failure_window: int = 0
    challenges: dict[str, int] = {}


class TwoFactorCode(BaseModel):
    code: str = Field(min_length=6, max_length=64)


class TwoFactorStatus(BaseModel):
    available: bool
    enrolled: bool
    mandatory: bool
    challenge: bool
    recovery_remaining: int
    recovery_saved: bool
    verification_required: bool

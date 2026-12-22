import pytest
from httpx import AsyncClient
from pytest_mock.plugin import MockerFixture

from lnbits.core.models.misc import SimpleStatus
from lnbits.fiat.base import FiatProvider, FiatSubscriptionResponse
from lnbits.fiat.revolut import REVOLUT_WEBHOOK_EVENTS
from lnbits.fiat.stripe import StripeWallet
from lnbits.settings import Settings


class _UnsetSecret:
    pass


UNSET_SECRET = _UnsetSecret()


class FakeTokenProvider:
    supports_connection_token = True

    def __init__(self, secret: str | None | _UnsetSecret = UNSET_SECRET):
        self._secret = (
            "connection-token" if isinstance(secret, _UnsetSecret) else secret
        )

    async def create_terminal_connection_token(self) -> dict[str, str]:
        if self._secret is None:
            return {}
        return {"secret": self._secret}


@pytest.mark.anyio
async def test_fiat_api_test_provider_and_subscription_lifecycle(
    client: AsyncClient,
    superuser_token: str,
    adminkey_headers_from: dict[str, str],
    from_wallet,
    settings: Settings,
    mocker: MockerFixture,
):
    settings.stripe_enabled = True
    settings.stripe_limits.allowed_users = [from_wallet.user]
    test_connection = mocker.patch(
        "lnbits.core.views.fiat_api.test_connection",
        mocker.AsyncMock(return_value=SimpleStatus(success=True, message="ok")),
    )
    response = await client.put(
        "/api/v1/fiat/check/stripe",
        headers={"Authorization": f"Bearer {superuser_token}"},
    )
    assert response.status_code == 200
    assert response.json()["success"] is True
    test_connection.assert_awaited_once_with("stripe")

    provider = mocker.Mock()
    provider.create_subscription = mocker.AsyncMock(
        return_value=FiatSubscriptionResponse(
            ok=True,
            subscription_request_id="sub-1",
            checkout_session_url="https://stripe.example/checkout",
        )
    )
    provider.cancel_subscription = mocker.AsyncMock(
        return_value=FiatSubscriptionResponse(ok=True, subscription_request_id="sub-1")
    )
    get_provider = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider",
        mocker.AsyncMock(return_value=provider),
    )

    mismatch = await client.post(
        "/api/v1/fiat/stripe/subscription",
        headers=adminkey_headers_from,
        json={
            "subscription_id": "sub-1",
            "quantity": 2,
            "payment_options": {"wallet_id": "wrong-wallet"},
        },
    )
    assert mismatch.status_code == 403

    created = await client.post(
        "/api/v1/fiat/stripe/subscription",
        headers=adminkey_headers_from,
        json={
            "subscription_id": "sub-1",
            "quantity": 2,
            "payment_options": {"memo": "hello", "wallet_id": from_wallet.id},
        },
    )
    assert created.status_code == 200
    assert created.json()["checkout_session_url"] == "https://stripe.example/checkout"
    provider.create_subscription.assert_awaited_once()
    assert provider.create_subscription.await_args is not None
    assert provider.create_subscription.await_args.args[2].wallet_id == from_wallet.id

    cancelled = await client.delete(
        "/api/v1/fiat/stripe/subscription/sub-1",
        headers=adminkey_headers_from,
    )
    assert cancelled.status_code == 200
    provider.cancel_subscription.assert_awaited_once_with("sub-1", from_wallet.id)
    assert get_provider.await_count == 3


@pytest.mark.anyio
async def test_subscription_provider_restricted_to_other_users(
    client: AsyncClient,
    adminkey_headers_from: dict[str, str],
    settings: Settings,
    mocker: MockerFixture,
):
    settings.stripe_enabled = True
    settings.stripe_limits.allowed_users = ["other-user"]
    get_provider = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider", return_value=None
    )

    url = "/api/v1/fiat/stripe/subscription"
    created = await client.post(
        url,
        headers=adminkey_headers_from,
        json={"subscription_id": "sub-1", "quantity": 1, "payment_options": {}},
    )
    cancelled = await client.delete(f"{url}/sub-1", headers=adminkey_headers_from)

    assert created.status_code == 403
    assert cancelled.status_code == 403
    get_provider.assert_not_awaited()


@pytest.mark.anyio
async def test_fiat_api_connection_token_validates_provider_configuration(
    client: AsyncClient,
    superuser_token: str,
    mocker: MockerFixture,
):
    headers = {"Authorization": f"Bearer {superuser_token}"}

    not_found = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider",
        mocker.AsyncMock(return_value=None),
    )
    missing = await client.post("/api/v1/fiat/stripe/connection_token", headers=headers)
    assert missing.status_code == 404
    assert not_found.await_count == 1

    unsupported_wallet = mocker.Mock(
        spec=FiatProvider, supports_connection_token=FiatProvider.supports_connection_token
    )
    unsupported_provider = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider",
        mocker.AsyncMock(return_value=unsupported_wallet),
    )
    unsupported = await client.post(
        "/api/v1/fiat/paypal/connection_token", headers=headers
    )
    assert unsupported.status_code == 400
    assert unsupported_provider.await_count == 1

    bad_wallet = FakeTokenProvider(secret=None)
    bad_provider = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider",
        mocker.AsyncMock(return_value=bad_wallet),
    )
    no_secret = await client.post(
        "/api/v1/fiat/stripe/connection_token", headers=headers
    )
    assert no_secret.status_code == 500
    assert no_secret.json()["detail"] == "Failed to create connection token"
    assert bad_provider.await_count == 1

    assert StripeWallet.supports_connection_token
    good_wallet = FakeTokenProvider(secret="tok_live")
    good_provider = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider",
        mocker.AsyncMock(return_value=good_wallet),
    )
    ok = await client.post("/api/v1/fiat/stripe/connection_token", headers=headers)
    assert ok.status_code == 200
    assert ok.json() == {"secret": "tok_live"}
    assert good_provider.await_count == 1


@pytest.mark.anyio
async def test_fiat_api_connection_token_respects_provider_allowed_users(
    client: AsyncClient,
    user_headers_from: dict[str, str],
    from_user,
    to_user,
    settings: Settings,
    mocker: MockerFixture,
):
    provider = mocker.patch(
        "lnbits.core.views.fiat_api.get_fiat_provider",
        mocker.AsyncMock(return_value=FakeTokenProvider(secret="tok_user")),
    )
    settings.stripe_enabled = True

    settings.stripe_limits.allowed_users = []
    unlisted = await client.post(
        "/api/v1/fiat/stripe/connection_token", headers=user_headers_from
    )
    assert unlisted.status_code == 403
    provider.assert_not_awaited()

    settings.stripe_limits.allowed_users = [to_user.id]
    denied = await client.post(
        "/api/v1/fiat/stripe/connection_token", headers=user_headers_from
    )
    assert denied.status_code == 403
    provider.assert_not_awaited()

    settings.stripe_limits.allowed_users = [from_user.id]
    allowed = await client.post(
        "/api/v1/fiat/stripe/connection_token", headers=user_headers_from
    )
    assert allowed.status_code == 200
    assert allowed.json() == {"secret": "tok_user"}

    settings.stripe_enabled = False
    disabled = await client.post(
        "/api/v1/fiat/stripe/connection_token", headers=user_headers_from
    )
    assert disabled.status_code == 403
    assert provider.await_count == 1

    # A provider opting in uses its own allowlist.
    settings.square_enabled = True
    settings.square_limits.allowed_users = []
    url = "/api/v1/fiat/square/connection_token"
    denied = await client.post(url, headers=user_headers_from)
    assert denied.status_code == 403
    assert provider.await_count == 1

    settings.square_limits.allowed_users = [from_user.id]
    allowed = await client.post(url, headers=user_headers_from)
    assert allowed.status_code == 200
    provider.assert_awaited_with("square")


@pytest.mark.anyio
async def test_fiat_api_connection_token_requires_admin_credentials(
    client: AsyncClient,
    superuser_token: str,
    settings: Settings,
    mocker: MockerFixture,
):
    settings.stripe_enabled = True
    settings.stripe_limits.allowed_users = [settings.super_user]
    mocker.patch(
        "lnbits.core.models.users.Account.has_password",
        new_callable=mocker.PropertyMock,
        return_value=False,
    )
    provider = mocker.patch("lnbits.core.views.fiat_api.get_fiat_provider")

    response = await client.post(
        "/api/v1/fiat/stripe/connection_token",
        headers={"Authorization": f"Bearer {superuser_token}"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "Admin users must have credentials configured."
    )
    provider.assert_not_awaited()


@pytest.mark.anyio
async def test_fiat_api_creates_revolut_webhook(
    client: AsyncClient,
    superuser_token: str,
    settings: Settings,
    mocker: MockerFixture,
):
    create_webhook = mocker.patch(
        "lnbits.core.views.fiat_api.RevolutWallet.create_webhook",
        mocker.AsyncMock(
            return_value={
                "id": "webhook_1",
                "url": "https://lnbits.example/api/v1/callback/revolut",
                "events": REVOLUT_WEBHOOK_EVENTS,
                "signing_secret": "whsec_1",
            }
        ),
    )

    response = await client.post(
        "/api/v1/fiat/revolut/webhook",
        headers={"Authorization": f"Bearer {superuser_token}"},
        json={
            "url": "https://lnbits.example/api/v1/callback/revolut",
            "endpoint": "https://sandbox-merchant.revolut.com",
            "api_secret_key": "secret_1",
            "api_version": "2026-04-20",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "id": "webhook_1",
        "url": "https://lnbits.example/api/v1/callback/revolut",
        "events": REVOLUT_WEBHOOK_EVENTS,
        "signing_secret": "whsec_1",
        "already_exists": False,
    }
    create_webhook.assert_awaited_once_with(
        url="https://lnbits.example/api/v1/callback/revolut",
        endpoint="https://sandbox-merchant.revolut.com",
        api_secret_key="secret_1",
        api_version="2026-04-20",
    )
    assert settings.revolut_payment_webhook_url == (
        "https://lnbits.example/api/v1/callback/revolut"
    )
    assert settings.revolut_webhook_signing_secret == "whsec_1"


@pytest.mark.anyio
async def test_fiat_api_rejects_local_revolut_webhook(
    client: AsyncClient,
    superuser_token: str,
    mocker: MockerFixture,
):
    create_webhook = mocker.patch(
        "lnbits.core.views.fiat_api.RevolutWallet.create_webhook",
        mocker.AsyncMock(
            side_effect=ValueError("Revolut webhook URL must be a clearnet URL.")
        ),
    )

    response = await client.post(
        "/api/v1/fiat/revolut/webhook",
        headers={"Authorization": f"Bearer {superuser_token}"},
        json={
            "url": "http://localhost:5000/api/v1/callback/revolut",
            "endpoint": "https://sandbox-merchant.revolut.com",
            "api_secret_key": "secret_1",
            "api_version": "2026-04-20",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == ("Revolut webhook URL must be a clearnet URL.")
    create_webhook.assert_awaited_once()

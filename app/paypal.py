import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from app.logging_config import log_event

Environment = Literal['sandbox', 'live']
API_ORIGIN = 'https://api-m.sandbox.paypal.com'
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str = field(repr=False)
    merchant_id: str
    webhook_id: str
    return_origin: str
    environment: Environment = 'sandbox'

    @property
    def api_origin(self) -> str:
        return 'https://api-m.paypal.com' if self.environment == 'live' else API_ORIGIN

    @property
    def checkout_hosts(self) -> frozenset[str]:
        if self.environment == 'live':
            return frozenset(('www.paypal.com', 'paypal.com'))
        return frozenset(('www.sandbox.paypal.com', 'sandbox.paypal.com'))

    @property
    def callback_prefix(self) -> str:
        return '/api/order/paypal/live' if self.environment == 'live' else '/api/order/paypal'

    @property
    def label(self) -> str:
        return 'PayPal Live' if self.environment == 'live' else 'PayPal Sandbox'


def settings(environment: Environment = 'sandbox', *, for_webhook: bool = False) -> Settings | None:
    is_live = environment == 'live'
    if os.getenv(f'PAYPAL_{environment.upper()}_ENABLED') != '1' and not (is_live and for_webhook):
        return None
    prefix = 'PAYPAL_LIVE_' if is_live else 'PAYPAL_'
    values = [os.getenv(f'{prefix}{name}', '').strip() for name in (
        'CLIENT_ID', 'CLIENT_SECRET', 'MERCHANT_ID', 'WEBHOOK_ID', 'RETURN_ORIGIN',
    )]
    if not all(values):
        return None
    try:
        origin = urlsplit(values[-1])
        if (origin.scheme != 'https' or not origin.hostname or origin.username is not None
                or origin.path not in ('', '/') or origin.query or origin.fragment):
            return None
    except ValueError:
        return None
    return Settings(*values[:-1], values[-1].rstrip('/'), environment)


def usd_cents(value) -> int:
    try:
        amount = Decimal(str(value)) * 100
        if not amount.is_finite() or amount != amount.to_integral_value() or not 0 < amount <= 1_000_000:
            raise ValueError('Invalid USD amount')
        return int(amount)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Invalid USD amount') from None


def usd(cents: int) -> str:
    return f'{cents // 100}.{cents % 100:02d}'


class Client:
    def __init__(self, http: httpx.AsyncClient, config: Settings):
        self.http = http
        self.config = config
        self.token = None

    def _json(self, response: httpx.Response, operation: str) -> dict:
        try:
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict):
                return payload
        except (httpx.HTTPError, ValueError):
            pass
        log_event(logger, logging.WARNING, 'order.external.provider_failed', operation=operation,
                  environment=self.config.environment, provider_status=response.status_code,
                  reason='invalid_response' if response.is_success else 'http_error')
        raise HTTPException(502, f'{self.config.label} request failed')

    async def call(self, method: str, path: str, *, request_id: str | None = None, body: dict | None = None) -> dict:
        operation = 'oauth'
        try:
            if self.token is None:
                response = await self.http.post(
                    '/v1/oauth2/token', auth=(self.config.client_id, self.config.client_secret),
                    data={'grant_type': 'client_credentials'},
                )
                self.token = self._json(response, operation).get('access_token')
                if not self.token:
                    log_event(logger, logging.WARNING, 'order.external.provider_failed', operation=operation,
                              environment=self.config.environment, reason='missing_access_token')
                    raise HTTPException(502, f'{self.config.label} did not return an access token')
            if path.endswith('/verify-webhook-signature'):
                operation = 'verify_signature'
            elif path.endswith('/capture'):
                operation = 'capture'
            else:
                operation = 'get_order' if method == 'GET' else 'create_order'
            headers = {'Authorization': f'Bearer {self.token}'}
            if request_id is not None:
                headers['PayPal-Request-Id'] = request_id
            return self._json(await self.http.request(method, path, headers=headers, json=body), operation)
        except httpx.RequestError as error:
            log_event(logger, logging.WARNING, 'order.external.provider_failed', operation=operation,
                      environment=self.config.environment, reason='network_error', error_type=type(error).__name__)
            raise HTTPException(502, f'{self.config.label} is temporarily unavailable') from None

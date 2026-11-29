"""API client for the Energy Locals integration."""

import datetime
import logging
import math
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime
from time import monotonic

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Energy Locals may answer a wrong password with a validation error.
_AUTH_STATUSES = (400, 401, 403)
_TIMEOUT = aiohttp.ClientTimeout(total=30)

API_BASE = "https://uml-myaccount-api-app-au.azurewebsites.net"
DATA_URL_TEMPLATE = f"{API_BASE}/utility-accounts/{{}}/usage-chart"
LOGIN_URL = f"{API_BASE}/user/authenticate"
PORTAL_URL = "https://urban.energylocals.com.au"


class EnergyLocalsAPIError(Exception):
    """Base exception for Energy Locals API failures."""


class EnergyLocalsAccountError(EnergyLocalsAPIError):
    """Raised when Energy Locals denies access to the utility account."""


class EnergyLocalsAuthError(EnergyLocalsAPIError):
    """Raised when Energy Locals rejects the configured credentials."""


class EnergyLocalsRateLimitError(EnergyLocalsAPIError):
    """Raised when Energy Locals asks the client to slow down."""

    def __init__(self, retry_after: float | None):
        super().__init__("Energy Locals rate limited requests")
        self.retry_after = retry_after


def _retry_after(resp):
    """Return a Retry-After delay from seconds or an HTTP date."""
    value = resp.headers.get(aiohttp.hdrs.RETRY_AFTER, "").strip()
    if value.isascii() and value.isdecimal():
        delay = float(value)
        return delay if math.isfinite(delay) else None
    try:
        retry_at = parsedate_to_datetime(value)
    except ValueError, OverflowError:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=datetime.UTC)
    return max(0.0, (retry_at - datetime.datetime.now(datetime.UTC)).total_seconds())


class EnergyLocalsAPI:
    """Client for the Energy Locals MyAccount API."""

    def __init__(self, session, username, password, account_id, *, retry_deadlines):
        self._session = session
        self._username = username
        self._password = password
        self._account_id = account_id
        self._retry_deadlines = retry_deadlines
        self._token = None

    def _get_headers(self):
        """Build headers for the MyAccount API."""
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": PORTAL_URL,
            "Referer": f"{PORTAL_URL}/",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    @asynccontextmanager
    async def _post(self, url, payload):
        if (deadline := self._retry_deadlines.get(self._account_id)) is not None:
            delay = deadline - monotonic()
            if delay > 0:
                raise EnergyLocalsRateLimitError(delay)
            del self._retry_deadlines[self._account_id]

        async with self._session.post(
            url, json=payload, headers=self._get_headers(), timeout=_TIMEOUT
        ) as response:
            if response.status == 429:
                delay = _retry_after(response)
                if delay:
                    deadline = monotonic() + delay
                    self._retry_deadlines[self._account_id] = max(
                        deadline, self._retry_deadlines.get(self._account_id, deadline)
                    )
                raise EnergyLocalsRateLimitError(delay)
            yield response

    async def login(self):
        """Authenticate and store the token."""
        payload = {"password": self._password, "username": self._username}
        try:
            async with self._post(LOGIN_URL, payload) as resp:
                if resp.status in _AUTH_STATUSES:
                    raise EnergyLocalsAuthError("Invalid Energy Locals credentials")
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise EnergyLocalsAPIError("Energy Locals login request failed") from err

        if not isinstance(data, dict):
            raise EnergyLocalsAPIError("Energy Locals returned invalid login data")
        token = data.get("token")
        if not token:
            raise EnergyLocalsAuthError("Login response did not contain a token")
        self._token = token

    async def get_data(self, date_obj):
        """Fetch usage data for a specific date."""
        if not self._token:
            await self.login()

        date_str = date_obj.strftime("%Y-%m-%d")
        url = DATA_URL_TEMPLATE.format(self._account_id)
        payload = {
            "endDate": date_str,
            "intervalMode": "INTERVAL",
            "startDate": date_str,
        }

        try:
            data = await self._fetch_usage(url, payload)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise EnergyLocalsAPIError(
                f"Unable to fetch Energy Locals data for {date_str}"
            ) from err

        if not isinstance(data, dict) or not isinstance(data.get("datasets"), list):
            raise EnergyLocalsAPIError(
                "Energy Locals returned an invalid usage response"
            )
        if not data["datasets"]:
            return []

        dataset = data["datasets"][0]
        if not isinstance(dataset, dict) or "data" not in dataset:
            raise EnergyLocalsAPIError("Energy Locals returned invalid dataset data")
        usage_data = dataset["data"]
        if not isinstance(usage_data, list):
            raise EnergyLocalsAPIError("Energy Locals returned invalid interval data")
        return usage_data

    async def _fetch_usage(self, url, payload):
        """Post a usage request, logging in again once if the token expired."""
        async with self._post(url, payload) as resp:
            if resp.status != 401:
                return await self._usage_json(resp)
        self._token = None
        _LOGGER.info("Energy Locals token expired; authenticating again")
        await self.login()
        async with self._post(url, payload) as resp:
            if resp.status == 401:
                raise EnergyLocalsAuthError(
                    "Energy Locals rejected the refreshed credentials"
                )
            return await self._usage_json(resp)

    @staticmethod
    async def _usage_json(resp):
        if resp.status == 403:
            raise EnergyLocalsAccountError(
                "Energy Locals denied access to the utility account"
            )
        resp.raise_for_status()
        return await resp.json(content_type=None)

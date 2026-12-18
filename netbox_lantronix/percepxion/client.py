# Shared code: this file is the same in netbox-lantronix and nautobot-app-ssot-lantronix.
# scripts/check_shared.py fails CI when the copies differ, so change both.
"""Percepxion API client that changes nothing. No NetBox, Nautobot or Django imports.

Every request goes through ``PercepxionClient._request``, which refuses any (method, path)
outside ``ALLOWED``, and any job other than `show sysconfig`, before touching the network.
Credentials and session tokens never appear in exception messages, logs or ``repr``. HTTPS is
required and TLS verification is on by default.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import requests

from .portconfig import parse_port_ssh
from .records import PxDevice, PxPort
from .telemetry import PxPortState, parse_port_states

# The package __init__ imports NetBox or Nautobot, so the version is pinned here, not imported.
CLIENT_VERSION = "0.10.1"
USER_AGENT = f"netbox-lantronix/{CLIENT_VERSION}"

LOGIN_PATH = "/v2/user/login"
LOGOUT_PATH = "/v1/user/token"
CONFIG_PATH = "/v1/telemetry/config/edit"
JOB_CREATE_PATH = "/v1/job/jobgroup/create"

ALLOWED: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", LOGIN_PATH),
        ("POST", "/v3/device/search"),
        ("POST", "/v3/port/search"),
        ("POST", "/v1/job/jobgroup/search"),
        ("POST", "/v1/telemetry/result/search"),
        ("POST", "/v1/telemetry/stat/view"),
        # Percepxion's name for reading a device's stored configuration. It changes nothing;
        # the call that saves a configuration is a different path and isn't listed.
        ("POST", CONFIG_PATH),
        # Starts a job. ``_request`` refuses any job but SYSCONFIG_JOB.
        ("POST", JOB_CREATE_PATH),
        # Ends this client's own session.
        ("DELETE", LOGOUT_PATH),
    }
)

TIMEOUT = (30, 60)  # connect, read (seconds)
PAGE_SIZE = 50
# Port search takes up to 1,000 rows a page (more is refused), so a fleet's ports are read
# in a few requests instead of one per 50 ports.
PORT_PAGE_SIZE = 1000
MAX_PAGES = 10_000  # guard against a server that never returns a short page
ITM_DEV_TYPE = "ltrx_itm"
SYSCONFIG_OPERATION = "show sysconfig"
COMPLETED = "Completed"
SYSCONFIG_JOB = {
    "description": "show sysconfig, run to identify the device type",
    "enable": True,
    "type": "command",
    "subtype": "cli",
    "op_code": "execute",
    "operation": SYSCONFIG_OPERATION,
}
# Percepxion refuses a job whose name was ever used before (HTTP 400, NAME_EXIST), finished or
# not, so each job's name ends in its own ID.
SYSCONFIG_JOB_NAME = "Lantronix integration: read exact model"
SYSCONFIG_JOB_NAME_RE = re.compile(re.escape(SYSCONFIG_JOB_NAME) + r" \([0-9a-f]{12}\)")


class PercepxionError(Exception):
    """Base class. Messages carry method, path and status only, never bodies or headers."""


class ForbiddenRequest(PercepxionError):
    """A request outside ALLOWED was attempted. Raised before any network I/O."""


class AuthError(PercepxionError):
    """The login itself was rejected (HTTP 400/401/403) or its response held no token."""


class PercepxionUnavailable(PercepxionError):
    """Network failure, timeout, redirect, unexpected status or malformed response.

    Includes 401/403 on a read after a good login: the account lacks access to that
    call, which says nothing about the credentials."""


class PartialData(PercepxionError):
    """A page after the first failed; results so far are incomplete."""

    def __init__(self, message: str, pages_read: int):
        super().__init__(message)
        self.pages_read = pages_read


class PercepxionClient:
    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        verify: bool = True,
        ca_bundle: str | None = None,
        proxy: str | None = None,
    ):
        parts = urlsplit(url or "")
        if parts.scheme.lower() != "https" or not parts.netloc:
            raise ValueError("Percepxion url must be an https:// URL")
        self.url = url.rstrip("/")
        self._username = username
        self._password = password
        self._session = requests.Session()
        self._session.verify = ca_bundle if ca_bundle else verify
        if proxy:
            self._session.proxies = {"https": proxy}
        self._session.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            }
        )
        self._logged_in = False
        self._refresh = ""

    def __repr__(self) -> str:
        return f"PercepxionClient(url={self.url!r}, verify={self._session.verify!r})"

    __str__ = __repr__

    # -- transport -----------------------------------------------------------------------------

    def _request(
        self, method: str, path: str, body: dict[str, Any], retry_login: bool = True
    ) -> dict[str, Any]:
        method = method.upper()
        if (method, path) not in ALLOWED:
            raise ForbiddenRequest(f"{method} {path} is not on the Percepxion allowlist")
        if path == JOB_CREATE_PATH:
            job = {k: v for k, v in body.items() if k not in ("device_id", "tenant_id")}
            name = str(job.pop("name", ""))
            if job != SYSCONFIG_JOB or not SYSCONFIG_JOB_NAME_RE.fullmatch(name):
                raise ForbiddenRequest(f"Only {SYSCONFIG_OPERATION} may be run through Percepxion")
        try:
            # Redirects are never followed: requests would send the session token, and on a
            # 307/308 the login body, to whatever host the response names.
            resp = self._session.request(
                method, self.url + path, json=body, timeout=TIMEOUT, allow_redirects=False
            )
        except requests.RequestException as exc:
            raise PercepxionUnavailable(f"{method} {path} failed: {type(exc).__name__}") from None
        status = resp.status_code
        if 300 <= status < 400:
            raise PercepxionUnavailable(f"{method} {path} was redirected (HTTP {status})")
        if path == LOGIN_PATH:
            if status in (400, 401, 403):
                raise AuthError(f"Percepxion login rejected (HTTP {status})")
        elif status == 401 and retry_login and self._logged_in:
            # The session ended mid-run. Log in again once; a rejected login raises AuthError.
            self._logged_in = False
            self.login()
            return self._request(method, path, body, retry_login=False)
        elif status in (401, 403):
            raise PercepxionUnavailable(f"{method} {path} not authorized (HTTP {status})")
        if not 200 <= status < 300:
            raise PercepxionUnavailable(f"{method} {path} returned HTTP {status}")
        try:
            data = resp.json()
        except ValueError:
            raise PercepxionUnavailable(f"{method} {path} returned non-JSON") from None
        if not isinstance(data, dict):
            raise PercepxionUnavailable(f"{method} {path} returned unexpected JSON")
        return data

    def login(self) -> None:
        data = self._request(
            "POST", LOGIN_PATH, {"username": self._username, "password": self._password}
        )
        token, csrf = data.get("token"), data.get("csrf_token")
        if not token or not csrf:
            raise AuthError("Percepxion login response held no session token")
        self._session.headers["x-mystq-token"] = str(token)
        self._session.headers["x-csrf-token"] = str(csrf)
        self._refresh = str(data.get("refresh_token") or "")
        self._logged_in = True

    def logout(self) -> None:
        """End this client's session as far as Percepxion allows. Never raises.

        Revokes the refresh token, forgets both tokens and closes the connection. Percepxion
        keeps an issued access token valid until it expires, so this can't end it early;
        it does stop the session being renewed.
        """
        try:
            if self._logged_in and self._refresh:
                self._request(
                    "DELETE", LOGOUT_PATH, {"refresh_tokens": [self._refresh]}, retry_login=False
                )
        except PercepxionError:
            pass  # best effort: an older Percepxion may not have the call
        finally:
            self._logged_in = False
            self._refresh = ""
            self._session.headers.pop("x-mystq-token", None)
            self._session.headers.pop("x-csrf-token", None)
            self._session.close()

    def _ensure_login(self) -> None:
        if not self._logged_in:
            self.login()

    def _page(self, path: str, body: dict[str, Any], page_index: int) -> dict[str, Any]:
        """First-page failures propagate as-is; later failures become PartialData."""
        try:
            return self._request("POST", path, body)
        except PercepxionError as exc:
            if page_index == 0:
                raise
            raise PartialData(
                f"POST {path} page {page_index + 1} failed: {exc}", pages_read=page_index
            ) from None

    def _search_after_pages(
        self, path: str, items_key: str, sort: str, page_size: int = 0
    ) -> Iterator[dict]:
        page_size = page_size or PAGE_SIZE
        self._ensure_login()
        search_after: Any = None
        for page_index in range(MAX_PAGES):
            body: dict[str, Any] = {
                "search_string": "*",
                "limit": page_size,
                "sort": sort,
                "order": "asc",
            }
            if search_after is not None:
                body["search_after"] = search_after
                body["pagination"] = "next"
            data = self._page(path, body, page_index)
            items = data.get(items_key) or []
            if not isinstance(items, list):
                raise PercepxionUnavailable(f"POST {path} returned unexpected JSON")
            yield from items
            next_after = data.get("sort_last")
            if len(items) < page_size or next_after in (None, "") or next_after == search_after:
                return
            search_after = next_after

    # -- reads ---------------------------------------------------------------------------------

    def iter_devices(self) -> Iterator[PxDevice]:
        for raw in self._search_after_pages("/v3/device/search", "search_results", "device_name"):
            if isinstance(raw, dict) and raw.get("dev_type") == ITM_DEV_TYPE:
                yield PxDevice.from_api(raw)

    def iter_ports(self) -> Iterator[PxPort]:
        for raw in self._search_after_pages("/v3/port/search", "result", "name", PORT_PAGE_SIZE):
            if isinstance(raw, dict):
                yield PxPort.from_api(raw)

    def port_states(self, device_id: str, org_id: str | None = None) -> dict[int, PxPortState]:
        """Attached-device state per port for one device (telemetry view, one call per device)."""
        self._ensure_login()
        body: dict[str, Any] = {"device_id": device_id, "selected": True}
        if org_id:
            body["tenant_id"] = org_id
        return parse_port_states(self._request("POST", "/v1/telemetry/stat/view", body))

    def port_ssh(self, device_id: str, org_id: str | None = None) -> dict[int, int]:
        """SSH TCP port per device port for one device, 0 where SSH to the port is off.

        Read from the device's stored configuration, one call per device. Only the port
        settings leave this method: see ``portconfig``.
        """
        self._ensure_login()
        body: dict[str, Any] = {"device_id": device_id}
        if org_id:
            body["tenant_id"] = org_id
        return parse_port_ssh(self._request("POST", CONFIG_PATH, body))

    def sysconfig_jobs(
        self, tenant_id: str | None = None
    ) -> dict[str, list[tuple[str, str, bool]]]:
        """device_id -> its `show sysconfig` jobs, newest first: (job_group_id, created_at,
        whether any unit in the job has finished).

        One job can run on many units, and then its status is a tally such as "1 Waiting 2
        Completed". That doesn't say which units finished, so ask ``cli_output`` per unit.
        """
        self._ensure_login()
        path = "/v1/job/jobgroup/search"
        found: dict[str, list[tuple[str, str, bool]]] = {}
        offset = 0
        for page_index in range(MAX_PAGES):
            body: dict[str, Any] = {
                # search_string matches job names, not operations; list all and filter below.
                "search_string": "",
                "type": "command",
                "subtype": "cli",
                "offset": offset,
                "limit": PAGE_SIZE,
            }
            if tenant_id:
                body["tenant_id"] = tenant_id
            data = self._page(path, body, page_index)
            jobs = data.get("jobgroup") or []
            if not isinstance(jobs, list):
                raise PercepxionUnavailable(f"POST {path} returned unexpected JSON")
            for job in jobs:
                if not isinstance(job, dict) or job.get("operation") != SYSCONFIG_OPERATION:
                    continue
                job_id = job.get("id")
                created = str(job.get("created_at") or "")
                done = COMPLETED in str(job.get("status") or "")
                device_ids = job.get("device_id") or []
                if isinstance(device_ids, str):
                    device_ids = [device_ids]
                if not job_id or not isinstance(device_ids, list):
                    continue
                for device_id in device_ids:
                    if device_id:
                        found.setdefault(str(device_id), []).append((str(job_id), created, done))
            offset += len(jobs)
            total = data.get("total_result")
            if len(jobs) < PAGE_SIZE or (isinstance(total, int) and offset >= total):
                break
        for entries in found.values():
            entries.sort(key=lambda e: _ts(e[1]), reverse=True)
        return found

    def request_sysconfig(self, device_ids: list[str], tenant_id: str | None = None) -> str:
        """Have Percepxion run `show sysconfig` on these units; returns the job group ID.

        The one command this client can start. It's read-only on the unit, and ``_request``
        refuses a job with any other content."""
        self._ensure_login()
        name = f"{SYSCONFIG_JOB_NAME} ({uuid.uuid4().hex[:12]})"
        body = {**SYSCONFIG_JOB, "name": name, "device_id": list(device_ids)}
        if tenant_id:
            body["tenant_id"] = tenant_id
        data = self._request("POST", JOB_CREATE_PATH, body)
        jobs = data.get("job")
        first = jobs[0] if isinstance(jobs, list) and jobs else None
        job_id = first.get("job_group_id") if isinstance(first, dict) else None
        if not job_id:
            raise PercepxionUnavailable(f"POST {JOB_CREATE_PATH} returned no job")
        return str(job_id)

    def cli_output_count(
        self, job_group_id: str, device_ids: list[str], tenant_id: str | None = None
    ) -> int:
        """How many of these units have returned output for one CLI job."""
        self._ensure_login()
        body: dict[str, Any] = {
            "type": "clicmd",
            "job_group_id": [job_group_id],
            "device_id": list(device_ids),
            "offset": 0,
            "limit": 1,
        }
        if tenant_id:
            body["tenant_id"] = tenant_id
        total = self._request("POST", "/v1/telemetry/result/search", body).get("total_results")
        return total if isinstance(total, int) and not isinstance(total, bool) else 0

    def cli_output(
        self, job_group_id: str, device_id: str, tenant_id: str | None = None
    ) -> str | None:
        """Raw `Results` text of one CLI job on one device (literal \\n kept), or None."""
        self._ensure_login()
        body: dict[str, Any] = {
            "type": "clicmd",
            "job_group_id": [job_group_id],
            "device_id": [device_id],
            "offset": 0,
            "limit": 1,
        }
        if tenant_id:
            body["tenant_id"] = tenant_id
        data = self._request("POST", "/v1/telemetry/result/search", body)
        measurements = data.get("measurements") or []
        if not measurements or not isinstance(measurements[0], dict):
            return None
        columns = measurements[0].get("columns") or []
        rows = measurements[0].get("rows") or []
        if "Results" not in columns or not rows or not isinstance(rows[0], list):
            return None
        idx = columns.index("Results")
        if idx >= len(rows[0]) or rows[0][idx] is None:
            return None
        return str(rows[0][idx])


def _ts(value: str) -> tuple[int, Any]:
    """Sort key for created_at: parsed ISO-8601 when possible, raw string otherwise."""
    try:
        return (1, datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return (0, value)

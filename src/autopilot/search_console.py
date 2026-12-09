"""Search Analytics requests and owner-facing interpretations of their evidence."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from .config import Config

GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
DISABLED = "Search Console is off. To use search data, set topics.gsc_enabled = true."


class DiagnosticError(RuntimeError):
    """The check could not complete. The message is safe to show the owner."""


def query_period(days: int) -> tuple[str, str]:
    # Preserve the reporting window used by topic planning and earlier audits.
    end = date.today() - timedelta(days=2)
    return (end - timedelta(days=days)).isoformat(), end.isoformat()


def gsc_token(cfg: Config, scopes: list[str] | None = None, *, interactive: bool = True) -> str:
    """OAuth access token from a service-account key or an OAuth client secret (token cached next to the config).

    `scopes` defaults to Search Console read-only; GA4 asks for analytics.readonly with the same credentials."""
    scopes = scopes or [GSC_SCOPE]
    cred_path = cfg.resolve(cfg.topics.gsc_credentials)
    if not cred_path.is_file():
        raise DiagnosticError(f"Set topics.gsc_credentials to your Google credentials file. No file was found at {cred_path}.")
    try:
        from google.auth.transport.requests import Request
    except ImportError as err:  # pragma: no cover - optional extra
        raise DiagnosticError("Install the Search Console dependencies with `uv sync --extra gsc`.") from err

    info = json.loads(cred_path.read_text())
    if not isinstance(info, dict):
        raise DiagnosticError("Set topics.gsc_credentials to a Google credentials JSON file. The file has an invalid format.")
    if info.get("type") == "service_account":
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_info(info, scopes=scopes)
    else:
        from google.oauth2.credentials import Credentials

        token_path = cfg.root / (".gsc-token.json" if scopes == [GSC_SCOPE] else ".google-analytics-token.json")
        creds = Credentials.from_authorized_user_file(str(token_path), scopes) if token_path.exists() else None
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            elif interactive:
                from google_auth_oauthlib.flow import InstalledAppFlow

                creds = InstalledAppFlow.from_client_secrets_file(str(cred_path), scopes).run_local_server(port=0)
            else:
                raise DiagnosticError("Search Console needs sign-in before it can compare traffic to these pages.")
            token_path.write_text(creds.to_json())
        return creds.token
    creds.refresh(Request())
    return creds.token


def gsc_query(
    client: httpx.Client, token: str, site: str, days: int, dimensions: list[str], row_limit: int = 5000,
    filters: list[dict[str, Any]] | None = None, *, period: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    start, end = period or query_period(days)
    body: dict[str, Any] = {
        "startDate": start,
        "endDate": end,
        "dimensions": dimensions,
        "rowLimit": row_limit,
    }
    if filters:
        body["dimensionFilterGroups"] = [{"filters": filters}]
    r = client.post(
        f"https://www.googleapis.com/webmasters/v3/sites/{quote(site, safe='')}/searchAnalytics/query",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
    )
    r.raise_for_status()
    payload = r.json()
    if not isinstance(payload, dict) or "error" in payload:
        raise ValueError("Invalid Search Analytics response")
    rows = payload.get("rows", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid Search Analytics rows")
    return rows


@dataclass
class Performance:
    rows: list[dict[str, Any]]
    message: str


def api_failure(error: httpx.HTTPStatusError, site: str) -> str:
    response = error.response
    try:
        detail = response.json()["error"]
        reasons = {entry.get("reason") for entry in detail.get("errors", []) + detail.get("details", [])}
        message = detail.get("message", "").lower()
    except (ValueError, KeyError, TypeError, AttributeError):
        reasons, message = set(), ""
    status = response.status_code
    if status == 429 or any("limit" in r.lower() or "quota" in r.lower() for r in reasons if isinstance(r, str)):
        return "Retry later. Google limited the number of requests. Access and data are still unknown."
    if "SERVICE_DISABLED" in reasons or ("accessNotConfigured" in reasons and "disabled" in message):
        return "Enable the Google Search Console API in your Cloud project, then retry. The API is disabled, so property access is untested."
    if "accessNotConfigured" in reasons:
        return ("Check the Cloud project’s status and Search Console API settings, then retry. "
                "Google blocked API access for the project.")
    if status == 401:
        return "Check your Google credentials and authorize access again. Google rejected the sign-in."
    if "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons or "authentication scopes" in message:
        return "Authorize the Search Console read-only scope and retry. The Google token lacks the required scope."
    if status == 403 and ("insufficientPermissions" in reasons or "permission" in message):
        return (f"Check that your connected Google account has read access to {site} in Search Console. "
                "Google denied this request.")
    if status >= 500 or status == 408:
        return f"Retry later. Google could not finish the check (HTTP {status}). Access and data are still unknown."
    if status == 404:
        return f"Check topics.gsc_site against the exact property in Search Console. Google could not find {site}."
    return f"Review the Google API error (HTTP {status}) before changing setup. Access and data are still unknown."


def access_token(cfg: Config, token_fn: Callable[[Config], str]) -> str:
    try:
        return token_fn(cfg)
    except DiagnosticError:
        raise
    except Exception as exc:
        if isinstance(exc, (FileNotFoundError, PermissionError, ValueError)):
            advice = "Set topics.gsc_credentials to a valid Google credentials file. Sign-in could not start."
        elif any(code in str(exc) for code in ("invalid_grant", "invalid_client", "unauthorized_client")):
            advice = "Check your Google credentials and authorize access again. Google rejected the sign-in."
        elif isinstance(exc, ImportError):
            advice = "Install the Search Console dependencies with `uv sync --extra gsc`."
        else:
            advice = "Retry sign-in. The credential check could not finish, so property access and data are unknown."
        raise DiagnosticError(advice) from exc


def page_context(client: httpx.Client, token: str, site: str, days: int, period: tuple[str, str], page: str) -> str:
    # Failure of this optional probe cannot invalidate the successful page query.
    try:
        sample = gsc_query(client, token, site, days, ["page"], 1, period=period)
    except (httpx.HTTPError, ValueError):
        return "Property-wide data is unknown."
    if not sample:
        return "Google also returned no page rows for the property."
    if sample[0].get("keys") == [page]:
        return "Google reported page-level data for this URL."
    if sample[0].get("keys"):
        return "Google reported data for another page on the property."
    return "Property-wide data is unknown."


def performance(cfg: Config, client: httpx.Client, days: int, dimensions: list[str], limit: int = 5000,
                *, page: str = "", token_fn: Callable[[Config], str] = gsc_token,
                read_rows: Callable[[], list[dict[str, Any]]] | None = None) -> Performance:
    """Interpret one request. On an empty page result, sample one page to establish property context."""
    site = cfg.topics.gsc_site.strip()
    period = query_period(days)
    window = f"{period[0]} to {period[1]}"
    context = "Property-wide data is unknown."
    try:
        if read_rows is not None:
            rows = read_rows()
        else:
            if not cfg.topics.gsc_enabled:
                return Performance([], DISABLED)
            if not site:
                raise DiagnosticError("Set topics.gsc_site to the exact property in Search Console. No property was selected.")
            token = access_token(cfg, token_fn)
            filters = [{"dimension": "page", "operator": "equals", "expression": page}] if page else None
            rows = gsc_query(client, token, site, days, dimensions, limit, filters, period=period)
            if page and not rows:
                context = page_context(client, token, site, days, period, page)
    except httpx.HTTPStatusError as exc:
        raise DiagnosticError(api_failure(exc, site)) from exc
    except (httpx.RequestError, ValueError) as exc:
        raise DiagnosticError("Retry later. The Search Console request could not finish. Access and data are still unknown.") from exc

    scope = "this page" if page else site
    if rows:
        return Performance(rows, f"Continue. Search Console returned performance data for {scope} ({window}).")
    if not page:
        kind = "search-term rows" if "query" in dimensions else "performance rows"
        return Performance([], f"Wait for data or check another period. Search Console can access {site} "
                               f"and returned no {kind} for {window}.")

    return Performance([], f"Wait for query data or check another period. Search Console can access {site} "
                           f"but returned no search terms for this page ({window}). {context}")

"""Compatibility adapter: existing runtime imports this module, but it is now
implemented with the Pipedream Connect SDK.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pipedream import Pipedream


def _client() -> Pipedream:
    client_id = os.environ.get("PIPEDREAM_CLIENT_ID")
    client_secret = os.environ.get("PIPEDREAM_CLIENT_SECRET")
    project_id = os.environ.get("PIPEDREAM_PROJECT_ID")
    env = os.environ.get("PIPEDREAM_PROJECT_ENVIRONMENT", "production")

    missing = [
        k
        for k, v in {
            "PIPEDREAM_CLIENT_ID": client_id,
            "PIPEDREAM_CLIENT_SECRET": client_secret,
            "PIPEDREAM_PROJECT_ID": project_id,
        }.items()
        if not v
    ]
    if missing:
        raise RuntimeError(f"Missing Pipedream config: {', '.join(missing)}")

    return Pipedream(
        client_id=client_id,
        client_secret=client_secret,
        project_id=project_id,
        project_environment=env,
    )


def get_pipedream_client() -> Pipedream:
    return _client()


def _with_app_param(connect_url: str, provider: str | None) -> str:
    if not connect_url or not provider:
        return connect_url
    parts = urlsplit(connect_url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params["app"] = provider
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def create_connect_session(
    origin_owner_id: str,
    origin_owner_name: str,
    origin_username: str | None = None,
    provider: str | None = None,
    categories: list[str] | None = None,
    expires_in: int = 604_800,
) -> dict[str, Any]:
    """Maintains old signature; returns {'auth_link_url': ...} shape."""
    del origin_owner_name, origin_username, categories
    cli = _client()

    token = cli.tokens.create(
        external_user_id=origin_owner_id,
        expires_in=min(int(expires_in), 14_400),
    )

    connect_url = getattr(token, "connect_link_url", None) or getattr(token, "connectLinkUrl", None)
    connect_url = _with_app_param(connect_url or "", provider)
    token_id = getattr(token, "id", None)
    return {
        "id": token_id or "",
        "session_id": token_id or "",
        "auth_link_url": connect_url or "",
        "url": connect_url or "",
    }


def _account_to_dict(acc: Any) -> dict[str, Any]:
    d = acc.model_dump() if hasattr(acc, "model_dump") else dict(acc)
    app = d.get("app") if isinstance(d.get("app"), dict) else {}
    app_name_slug = app.get("name_slug") or app.get("name") or ""
    status = d.get("status") or ("connected" if d.get("healthy", True) else "error")
    return {
        "id": d.get("id"),
        "account_id": d.get("id"),
        "provider": app_name_slug,
        "provider_name": app_name_slug,
        "provider_login": d.get("name") or d.get("external_id"),
        "login": d.get("name") or d.get("external_id"),
        "email": d.get("email"),
        "name": d.get("name") or d.get("external_id"),
        "status": status,
        "status_reasons": d.get("status_reasons") or [],
        "raw": d,
    }


def list_accounts(origin_owner_id: str | None = None) -> list[dict[str, Any]]:
    if not origin_owner_id:
        return []
    cli = _client()
    try:
        rows = cli.accounts.list_by_external_user(origin_owner_id)
    except Exception as e:  # noqa: BLE001
        msg = str(e).lower()
        # Pipedream returns 404 "record not found" until the external user
        # has at least one connected account; treat as empty, not an error.
        if "status_code: 404" in msg or "record not found" in msg:
            return []
        raise
    return [_account_to_dict(a) for a in rows]

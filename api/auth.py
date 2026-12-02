import hmac
import json
import logging
import os
from typing import Dict, Optional

from fastapi import Header, HTTPException, status

logger = logging.getLogger(__name__)


def _is_truthy(value: Optional[str], default: bool = True) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def parse_node_tokens(raw: Optional[str]) -> Dict[str, str]:
    """
    Parse INGEST_NODE_TOKENS from either JSON object ('{"beta":"tok"}')
    or comma-separated 'node_id:token' pairs ('beta:tok1,gamma:tok2').
    """
    if not raw or not raw.strip():
        return {}

    text = raw.strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return {
                    str(k).strip(): str(v).strip()
                    for k, v in parsed.items()
                    if str(k).strip() and str(v).strip()
                }
        except json.JSONDecodeError as exc:
            logger.error("Failed to parse INGEST_NODE_TOKENS as JSON: %s", exc)
            return {}

    tokens: Dict[str, str] = {}
    for entry in text.split(","):
        item = entry.strip()
        if not item or ":" not in item:
            continue
        node_id, token = item.split(":", 1)
        node_id = node_id.strip()
        token = token.strip()
        if node_id and token:
            tokens[node_id] = token
    return tokens


def extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    return None


def verify_ingest_token(
    node_id: str,
    x_node_token: Optional[str] = None,
    authorization: Optional[str] = None,
) -> None:
    """
    Verify ingestion credentials for a given node_id.
    Fails closed by default unless REQUIRE_INGEST_AUTH is explicitly false.
    """
    if not _is_truthy(os.getenv("REQUIRE_INGEST_AUTH"), default=True):
        return

    node_tokens = parse_node_tokens(os.getenv("INGEST_NODE_TOKENS"))
    shared_token = (os.getenv("INGEST_API_TOKEN") or "").strip()

    if not node_tokens and not shared_token:
        logger.error("Ingestion authentication enabled but no INGEST_NODE_TOKENS or INGEST_API_TOKEN configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ingestion authentication is not configured on the server.",
        )

    supplied = (x_node_token or "").strip() or extract_bearer_token(authorization)
    if not supplied:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing ingestion authentication token (X-Node-Token).",
        )

    # Check node-specific token mapping first when defined
    if node_tokens:
        expected_node_token = node_tokens.get(node_id)
        if expected_node_token is not None:
            if hmac.compare_digest(supplied, expected_node_token):
                return
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid ingestion token for node.",
            )
        # If node_tokens is configured and this node has no entry, fall back to shared_token only if set
        if not shared_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Node is not registered for ingestion.",
            )

    if shared_token and hmac.compare_digest(supplied, shared_token):
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid ingestion token.",
    )


def require_admin_auth(
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> None:
    """
    Protect privileged administrative actions (e.g. simulation start/stop).
    Fails closed by default unless REQUIRE_ADMIN_AUTH is explicitly false.
    """
    if not _is_truthy(os.getenv("REQUIRE_ADMIN_AUTH"), default=True):
        return

    expected_token = (os.getenv("SIMULATION_ADMIN_TOKEN") or os.getenv("ADMIN_API_TOKEN") or "").strip()
    if not expected_token:
        logger.error("Admin authentication enabled but SIMULATION_ADMIN_TOKEN/ADMIN_API_TOKEN is not configured.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Administrative authentication is not configured on the server.",
        )

    supplied = (x_admin_token or "").strip() or extract_bearer_token(authorization)
    if not supplied:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing administrative token (X-Admin-Token or Bearer token).",
        )

    if not hmac.compare_digest(supplied, expected_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid administrative token.",
        )

import base64
import json
import urllib.parse

SANDBOX_API_BASE = "https://api-m.sandbox.paypal.com"
LIVE_API_BASE = "https://api-m.paypal.com"

LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def safe_get(data, keys, default=None):
    """
    Recursively calls .get() on a dictionary to safely access nested keys.

    Args:
        data (dict): The dictionary to access.
        keys (list): The list of keys to access, in order.
        default: The value to return if any key is missing or not a dictionary.
    """
    if not keys:
        return data
    key = keys[0]
    value = data.get(key)
    if not keys[1:]:
        return value if value is not None else default
    if isinstance(value, dict):
        return safe_get(value, keys[1:], default=default)
    return default


def resolve_paypal_api_base(endpoint: str | None) -> str:
    """Map stored endpoint settings to the PayPal REST API host."""
    value = (endpoint or "live").strip().rstrip("/")
    lowered = value.lower()
    if lowered in {"sandbox", "test"} or "sandbox" in lowered:
        return SANDBOX_API_BASE
    if lowered in {"live", "production"}:
        return LIVE_API_BASE
    if lowered.startswith("http://") or lowered.startswith("https://"):
        if lowered.startswith("https://api.paypal.com"):
            return LIVE_API_BASE
        if lowered.startswith("https://api.sandbox.paypal.com"):
            return SANDBOX_API_BASE
        return value
    return LIVE_API_BASE


def is_paypal_sandbox(endpoint: str | None) -> bool:
    return resolve_paypal_api_base(endpoint) == SANDBOX_API_BASE


def canonical_paypal_endpoint(endpoint: str | None) -> str:
    """Return live or sandbox for stored endpoint aliases and legacy URLs."""
    return "sandbox" if is_paypal_sandbox(endpoint) else "live"


def uses_paypal_connect(settings) -> bool:
    return bool(settings.connect_client_id and settings.connect_secret_key)


CONNECT_STATE_UNAVAILABLE = "unavailable"
CONNECT_STATE_PENDING = "pending"
CONNECT_STATE_CONNECTED = "connected"


def paypal_connect_state(settings) -> str:
    """Describe how far the event is through PayPal Connect onboarding.

    ``unavailable`` means the platform has no Connect credentials, so the event
    has to fall back to its own REST credentials.
    """
    if not uses_paypal_connect(settings):
        return CONNECT_STATE_UNAVAILABLE
    return CONNECT_STATE_CONNECTED if settings.connect_user_id else CONNECT_STATE_PENDING


def paypal_can_return_to(url: str) -> bool:
    """Whether PayPal will send a seller back to this URL after onboarding.

    PayPal loads the return URL in the seller's browser and only accepts public
    HTTPS addresses. For anything else it drops the URL and ends the flow on the
    PayPal dashboard instead, so the onboarding result never reaches us.
    """
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme != "https":
        return False
    hostname = parsed.hostname or ""
    if not hostname or hostname in LOCAL_HOSTNAMES:
        return False
    return not hostname.endswith((".localhost", ".local"))


def paypal_merchant_can_receive_payments(merchant_info: dict) -> bool:
    """Whether PayPal reports an onboarded account as able to process payments.

    PayPal treats a seller as onboarded only once payments are receivable and the
    primary email address is confirmed. Fields that PayPal did not send are taken
    as fulfilled, so a sparse response does not block the connection.
    """
    return bool(merchant_info.get("payments_receivable", True) and merchant_info.get("primary_email_confirmed", True))


def paypal_is_configured(settings) -> bool:
    """Whether PayPal has everything it needs to process a payment."""
    state = paypal_connect_state(settings)
    if state == CONNECT_STATE_CONNECTED:
        return True
    if state == CONNECT_STATE_PENDING:
        return False
    return bool(settings.client_id and settings.secret)


COMPLETED_CAPTURE_STATUSES = frozenset({"COMPLETED", "PARTIALLY_REFUNDED"})


def paypal_payee_block(merchant_id: str | None) -> dict | None:
    """Omit payee entirely unless Connect provided a merchant id (empty payee breaks checkout)."""
    if not merchant_id:
        return None
    return {"merchant_id": merchant_id}


def paypal_captures(info_data: dict | None):
    """Yield capture dicts from a PayPal order or payment info payload."""
    if not info_data:
        return
    for unit in info_data.get("purchase_units") or []:
        if not isinstance(unit, dict):
            continue
        for capture in safe_get(unit, ["payments", "captures"], []) or []:
            if isinstance(capture, dict):
                yield capture


def paypal_payment_matches_capture(info_data: dict | None, capture_id: str | None) -> bool:
    if not capture_id:
        return False
    return any(
        capture.get("id") == capture_id and capture.get("status") in COMPLETED_CAPTURE_STATUSES
        for capture in paypal_captures(info_data)
    )


def paypal_approval_href(order: dict | None) -> str | None:
    """PayPal returns payer-action on newer Orders APIs and approve on older ones."""
    if not order:
        return None
    for link in order.get("links") or []:
        if not isinstance(link, dict):
            continue
        if link.get("rel") in {"payer-action", "approve"}:
            href = link.get("href")
            if href:
                return href
    return None


def paypal_error_reason(response, fallback: str = "") -> str:
    """Extract a human-readable error from a PayPal HTTP response."""
    try:
        body = response.json()
    except ValueError:
        return fallback or getattr(response, "reason", "") or "Unknown PayPal error"

    details = body.get("details") or []
    detail_parts = [
        part
        for detail in details
        if isinstance(detail, dict)
        for part in [detail.get("description") or detail.get("issue") or ""]
        if part
    ]
    message = body.get("message") or body.get("error_description") or body.get("error")

    if detail_parts:
        details_str = "; ".join(detail_parts)
        if message:
            return f"{message} ({details_str})"
        return details_str

    return message or fallback or getattr(response, "reason", "") or "Unknown PayPal error"


def build_paypal_auth_assertion(client_id: str, merchant_id: str | None) -> str:
    """Build a PayPal-Auth-Assertion JWT with alg=none as required by PayPal."""
    if not client_id or not merchant_id:
        return ""

    def b64url(payload: dict) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = b64url({"alg": "none", "typ": "JWT"})
    body = b64url({"iss": client_id, "payer_id": merchant_id})
    return f"{header}.{body}."


def paypal_scalar_fields(data, keys):
    if not isinstance(data, dict):
        return {}
    return {key: data[key] for key in keys if isinstance(data.get(key), (str, int, float))}


def paypal_reconciliation_data(data):
    result = paypal_scalar_fields(data, ("id", "status", "update_time", "sale_id", "parent_payment"))
    if isinstance(data, dict) and isinstance(data.get("amount"), dict):
        result["amount"] = paypal_scalar_fields(data["amount"], ("value", "currency_code", "total", "currency"))
    return result


def paypal_webhook_summary(data: object) -> dict:
    summary = paypal_scalar_fields(data, ("id", "event_type", "resource_type", "create_time"))
    if isinstance(data, dict) and "resource" in data:
        summary["resource"] = paypal_reconciliation_data(data["resource"])
    return summary


def shredded_paypal_info(data):
    result = paypal_reconciliation_data(data)
    result.update({"_shredded": True, "payer": {"payer_info": {"email": "█"}}, "purchase_units": []})
    units = data.get("purchase_units") if isinstance(data, dict) else None
    for unit in units if isinstance(units, list) else []:
        if not isinstance(unit, dict):
            continue
        clean_unit = paypal_reconciliation_data(unit)
        clean_unit["payments"] = {}
        payments = unit.get("payments")
        if isinstance(payments, dict):
            for kind in ("captures", "authorizations", "refunds"):
                records = payments.get(kind)
                if isinstance(records, list):
                    clean_unit["payments"][kind] = [paypal_reconciliation_data(row) for row in records]
        result["purchase_units"].append(clean_unit)
    return result

import asyncio
import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .config import settings
from .payment_common import PaymentConfirmError, normalize_rmb

logger = logging.getLogger("coincoin.epay")

CALLBACK_SIGN_KEYS = {
    "pid",
    "trade_no",
    "out_trade_no",
    "type",
    "name",
    "money",
    "trade_status",
    "param",
    "sign",
    "sign_type",
}

PAY_TYPES = ("alipay", "wxpay")

# The signature is MD5 over "k=v&k=v" + key with unescaped values, so a value that
# contains "&" can be split into extra fields that still match the signature.
_UNSIGNABLE_CHARS = re.compile(r"[&\x00-\x1f\x7f]")
_KEY_IN_URL = re.compile(r"([?&]key=)[^&\s\"]+", re.IGNORECASE)


class EpayVerificationError(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class EpayGatewayError(Exception):
    """The gateway could not give a trustworthy answer about an order."""


class EpayOrderUnpaidError(Exception):
    """The gateway answered, and the order is not paid."""


@dataclass(frozen=True)
class EpayPaidOrder:
    order_no: str
    trade_no: str
    money: str


class GatewayKeyLogFilter(logging.Filter):
    """Hide the merchant key: order lookup is GET-only, and httpx logs full URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _KEY_IN_URL.sub(r"\1***", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


def _stringify_params(params: dict[str, Any]) -> dict[str, str]:
    return {
        str(key): "" if value is None else str(value)
        for key, value in params.items()
    }


def _filtered_sign_params(params: dict[str, Any]) -> dict[str, str]:
    return {
        key: value
        for key, value in sorted(_stringify_params(params).items())
        if key not in ("sign", "sign_type") and value != ""
    }


def epay_submit_url() -> str:
    return settings.epay_api_url.rstrip("/") + "/submit.php"


def epay_query_url() -> str:
    return settings.epay_api_url.rstrip("/") + "/api.php"


def epay_configured() -> bool:
    return bool(settings.epay_pid) and bool(settings.epay_key) and bool(settings.epay_api_url)


def enabled_pay_types() -> tuple[str, ...]:
    configured = {item.strip().lower() for item in settings.epay_pay_types.split(",")}
    return tuple(pay_type for pay_type in PAY_TYPES if pay_type in configured)


def _reject_unsignable_values(params: dict[str, str]) -> None:
    for key, value in params.items():
        if _UNSIGNABLE_CHARS.search(value):
            raise EpayVerificationError(f"payment parameter {key} contains unsafe characters")


def generate_epay_sign(params: dict[str, Any], key: str | None = None) -> str:
    secret = key or settings.epay_key
    if not secret:
        raise RuntimeError("epay key is not configured")

    sign_str = "&".join(f"{k}={v}" for k, v in _filtered_sign_params(params).items())
    sign_str += secret
    return hashlib.md5(sign_str.encode("utf-8")).hexdigest()


def verify_epay_sign(params: dict[str, Any], key: str | None = None) -> bool:
    expected = _stringify_params(params).get("sign", "")
    if not expected:
        return False
    return hmac.compare_digest(generate_epay_sign(params, key=key).encode(), expected.encode())


def extract_epay_params_from_proof_url(proof_url: str) -> dict[str, str]:
    raw = (proof_url or "").strip()
    if not raw:
        raise EpayVerificationError("proof_url is required")

    parsed = urlparse(raw)
    query = parsed.query
    if not query:
        query = raw[1:] if raw.startswith("?") else raw

    params = {
        key: values[-1]
        for key, values in parse_qs(query, keep_blank_values=True).items()
        if values
    }
    if not params:
        raise EpayVerificationError("unable to parse payment proof URL")
    return params


def verify_epay_callback_params(
    params: dict[str, Any],
    *,
    require_success: bool = True,
) -> dict[str, str]:
    raw_params = _stringify_params(params)
    normalized = {
        key: value
        for key, value in raw_params.items()
        if key in CALLBACK_SIGN_KEYS
    }

    if not epay_configured():
        raise EpayVerificationError("epay is not configured on coincoin-proxy")
    _reject_unsignable_values(normalized)
    if not verify_epay_sign(normalized):
        raise EpayVerificationError("payment signature verification failed")
    if normalized.get("sign_type", "MD5").upper() != "MD5":
        raise EpayVerificationError("unsupported sign_type")
    if normalized.get("pid", "") != str(settings.epay_pid):
        raise EpayVerificationError("payment pid mismatch")

    order_no = normalized.get("out_trade_no", "")
    if not order_no:
        raise EpayVerificationError("payment callback missing out_trade_no")

    trade_no = normalized.get("trade_no", "")
    if not trade_no:
        raise EpayVerificationError("payment callback missing trade_no")

    money = normalized.get("money", "")
    if not money:
        raise EpayVerificationError("payment callback missing money")

    trade_status = normalized.get("trade_status", "").upper()
    if require_success and trade_status != "TRADE_SUCCESS":
        raise EpayVerificationError("payment not completed")

    normalized["out_trade_no"] = order_no
    normalized["trade_no"] = trade_no
    normalized["money"] = normalize_rmb(money)
    normalized["trade_status"] = trade_status
    return normalized


def build_epay_submit_url(
    *,
    out_trade_no: str,
    name: str,
    money: str,
    pay_type: str,
    notify_url: str,
    return_url: str,
) -> str:
    if not epay_configured():
        raise RuntimeError("epay credentials are not configured")

    params: dict[str, Any] = {
        "pid": settings.epay_pid,
        "type": pay_type,
        "out_trade_no": out_trade_no,
        "notify_url": notify_url,
        "return_url": return_url,
        "name": name,
        "money": normalize_rmb(money),
    }
    _reject_unsignable_values(_stringify_params(params))

    params["sign"] = generate_epay_sign(params)
    params["sign_type"] = "MD5"
    return epay_submit_url() + "?" + urlencode(_stringify_params(params))


async def query_epay_order(out_trade_no: str, *, timeout: float = 10.0) -> dict[str, Any]:
    if not epay_configured():
        raise EpayGatewayError("epay credentials are not configured")

    async def _get() -> httpx.Response:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.get(
                epay_query_url(),
                params={
                    "act": "order",
                    "pid": settings.epay_pid,
                    "key": settings.epay_key,
                    "out_trade_no": out_trade_no,
                },
            )

    try:
        # httpx timeouts are per phase; the outer one bounds the whole lookup.
        resp = await asyncio.wait_for(_get(), timeout=timeout)
    except (httpx.HTTPError, asyncio.TimeoutError) as exc:
        raise EpayGatewayError(f"order lookup failed: {type(exc).__name__}") from exc

    if resp.status_code != 200:
        raise EpayGatewayError(f"order lookup returned HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise EpayGatewayError("order lookup returned a non-JSON response") from exc
    if not isinstance(data, dict):
        raise EpayGatewayError("order lookup returned an unexpected response")
    return data


async def fetch_paid_order(out_trade_no: str, *, timeout: float = 10.0) -> EpayPaidOrder:
    """Return the gateway's own record of a paid order, or raise.

    This is what authorizes crediting. A callback signature only proves knowledge
    of the merchant key; this answer comes from the gateway itself over TLS.
    """
    data = await query_epay_order(out_trade_no, timeout=timeout)
    if str(data.get("code")) != "1":
        msg = str(data.get("msg") or "")
        # The hosted page registers the order on first visit, so an order whose
        # page was never opened is simply unknown to the gateway.
        if "订单" in msg and "不存在" in msg:
            raise EpayOrderUnpaidError(msg)
        raise EpayGatewayError(f"order lookup rejected: {msg[:200]}")
    if str(data.get("pid") or "") != str(settings.epay_pid):
        raise EpayGatewayError("order lookup returned another merchant's order")
    if str(data.get("out_trade_no") or "") != out_trade_no:
        raise EpayGatewayError("order lookup returned a different order")
    if str(data.get("status")) != "1":
        raise EpayOrderUnpaidError("payment not completed")

    trade_no = str(data.get("trade_no") or "").strip()
    money = str(data.get("money") or "").strip()
    if not trade_no or not money:
        raise EpayGatewayError("paid order is missing trade_no or money")
    try:
        return EpayPaidOrder(order_no=out_trade_no, trade_no=trade_no, money=normalize_rmb(money))
    except PaymentConfirmError as exc:
        raise EpayGatewayError("paid order has an invalid amount") from exc

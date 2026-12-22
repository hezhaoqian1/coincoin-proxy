"""
支付订单：由 CoinCoin 统一创建、验签确认、幂等入账
- POST /v1/orders/create  — 前端带 API Key 调用，proxy 生成订单入库并直连 Epay 生成 pay_url
- POST /v1/orders/confirm — 前端轮询到账：向支付网关查单，网关确认已付款才入账
- POST /v1/orders/confirm-return — 未登录的支付回跳：先验签，再同样向网关查单
"""
import logging
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .db import get_db
from .epay import (
    EpayGatewayError,
    EpayOrderUnpaidError,
    EpayVerificationError,
    build_epay_submit_url,
    enabled_pay_types,
    epay_configured,
    extract_epay_params_from_proof_url,
    fetch_paid_order,
    verify_epay_callback_params,
)
from .billing import (
    CREDIT_CATALOG_VERSION,
    CREDIT_PURCHASE_ACTION,
    BillingError,
    PaymentProduct,
    credit_product_by_id,
    validate_product_purchase,
)
from .billing import get_available_balance_cents, serialize_billing_state
from .models import PaymentOrder
from .payment_common import PaymentConfirmError, confirm_paid_order, quote_payment_cents
from .proxy import authenticate_user
from .rate_limiter import rate_limiter
from .schemas import (
    OrderConfirmRequest,
    OrderConfirmResponse,
    OrderCreateRequest,
    OrderCreateResponse,
)
from .security import generate_id
from .station_settlement import attach_station_to_order

router = APIRouter(prefix="/v1", tags=["payment"])
logger = logging.getLogger("coincoin.payment")

CONFIRM_RATE_LIMIT = 30  # per user per minute
CREATE_RATE_LIMIT = 6  # per user per minute
MAX_PENDING_ORDERS_PER_HOUR = 10  # per user; unpaid orders each cost gateway lookups
ORDER_QUERY_RATE_LIMIT = 20  # gateway lookups per order per minute from browser polling


def _public_base_url(request: Request) -> str:
    """
    Best-effort public base URL detection.
    Prefer explicit COINCOIN_SELF_BASE_URL. Otherwise honor common reverse-proxy headers.
    """
    if settings.self_base_url:
        base = settings.self_base_url.strip().rstrip("/")
        if "://" not in base:
            base = f"https://{base}"
        return base

    xf_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    xf_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = xf_host or request.headers.get("host", "").strip()

    scheme = xf_proto or request.url.scheme
    if host:
        base = f"{scheme}://{host}".rstrip("/")
        if "://" not in base:
            base = f"https://{host}".rstrip("/")
        return base
    return str(request.base_url).rstrip("/")


def _translate_confirm_error(exc: PaymentConfirmError) -> HTTPException:
    if exc.status_code == 404:
        return HTTPException(status.HTTP_404_NOT_FOUND, exc.detail)
    if exc.status_code == 409:
        return HTTPException(status.HTTP_409_CONFLICT, exc.detail)
    if exc.status_code == 400:
        return HTTPException(status.HTTP_400_BAD_REQUEST, exc.detail)
    return HTTPException(status.HTTP_400_BAD_REQUEST, exc.detail)


async def confirm_order_with_gateway(order_no: str, db: AsyncSession, *, timeout: float = 10.0) -> dict:
    """Credit an order only after the payment gateway itself reports it as paid."""
    try:
        paid = await fetch_paid_order(order_no, timeout=timeout)
    except EpayOrderUnpaidError as exc:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "payment not completed") from exc
    except EpayGatewayError as exc:
        logger.warning("payment gateway lookup failed for %s: %s", order_no, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "payment query unavailable") from exc

    try:
        return await confirm_paid_order(
            order_no=order_no,
            money=paid.money,
            trade_no=paid.trade_no,
            db=db,
        )
    except PaymentConfirmError as exc:
        logger.error(
            "paid order %s could not be credited: %s (gateway money=%s trade_no=%s)",
            order_no, exc.detail, paid.money, paid.trade_no,
        )
        raise _translate_confirm_error(exc) from exc


async def _confirm_polled_order(order_no: str, db: AsyncSession) -> dict:
    """Same check for browser polling, without forwarding every poll to the gateway."""
    if not await rate_limiter.allow(f"order_query:{order_no}", ORDER_QUERY_RATE_LIMIT):
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "payment not completed")
    return await confirm_order_with_gateway(order_no, db)


def _gateway_product_name(product: PaymentProduct) -> str:
    """Payer-visible product name. Server-made: client text must never be signed."""
    price = format(product.money_decimal.normalize(), "f")
    return f"{settings.epay_site_name} API 调用额度 {price}元档".strip()


async def _pending_orders_last_hour(db: AsyncSession, user_id: str) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(PaymentOrder)
            .where(
                PaymentOrder.user_id == user_id,
                PaymentOrder.status == "pending",
                PaymentOrder.created_at >= datetime.utcnow() - timedelta(hours=1),
            )
        )
        or 0
    )


def _response_from_confirm_result(result: dict, message: str) -> OrderConfirmResponse:
    order = result["order"]
    available_cents = int(result["available_cents"])
    return OrderConfirmResponse(
        success=True,
        order_no=order.order_no,
        amount_rmb=result["amount_rmb"],
        added_cents=result["added_cents"],
        new_balance=available_cents,
        new_balance_usd=available_cents / 100,
        available_cents=available_cents,
        available_usd=available_cents / 100,
        billing_action=result.get("billing_action"),
        message=message,
    )


async def _attach_available_balance(result: dict, db: AsyncSession) -> dict:
    user = result.get("user")
    if not user:
        return result
    if result.get("available_cents") is not None:
        return result
    snapshot = await get_available_balance_cents(db, user)
    result["available_cents"] = int(snapshot.get("available_cents", int(getattr(user, "balance", 0) or 0)))
    return result


async def _confirm_order_with_signed_proof(payload: OrderConfirmRequest, db: AsyncSession) -> dict:
    if not payload.proof_url:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "payment proof URL is required")
    try:
        callback_params = verify_epay_callback_params(
            extract_epay_params_from_proof_url(payload.proof_url),
            require_success=True,
        )
    except EpayVerificationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.detail) from exc

    if callback_params["out_trade_no"] != payload.order_no:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "payment proof does not match this order")

    return await _confirm_polled_order(payload.order_no, db)


def _payment_order_payload(order: PaymentOrder) -> dict:
    return {
        "id": order.id,
        "order_no": order.order_no,
        "amount_rmb": order.amount_rmb,
        "add_balance_cents": order.add_balance_cents,
        "add_balance_usd": order.add_balance_cents / 100,
        "product_id": getattr(order, "product_id", "") or "",
        "catalog_version": getattr(order, "catalog_version", None),
        "purchase_action": getattr(order, "purchase_action", None),
        "promised_credit_cents": getattr(order, "promised_credit_cents", None),
        "status": order.status,
        "pay_type": getattr(order, "pay_type", None),
        "trade_no": order.trade_no,
        "created_at": order.created_at,
        "confirmed_at": order.confirmed_at,
    }


@router.get("/orders")
async def list_orders(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    cached = await authenticate_user(request, db)
    result = await db.execute(
        select(PaymentOrder)
        .where(PaymentOrder.user_id == cached.id)
        .order_by(PaymentOrder.created_at.desc())
        .limit(limit)
    )
    return [_payment_order_payload(order) for order in result.scalars().all()]


@router.get("/billing/state")
async def billing_state(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    cached = await authenticate_user(request, db)
    snapshot = await get_available_balance_cents(db, cached)
    return serialize_billing_state(
        snapshot.get("subscription"),
        snapshot.get("traffic_packs") or [],
        cached,
        credit_cents=snapshot.get("credit_cents", 0),
    )


@router.post("/orders/create", response_model=OrderCreateResponse)
async def create_order(
    payload: OrderCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    cached = await authenticate_user(request, db)
    user_id = cached.id

    if not epay_configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "payment service is not configured")

    if payload.pay_type not in enabled_pay_types():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unsupported payment method")

    if not await rate_limiter.allow(f"order_create:{user_id}", CREATE_RATE_LIMIT):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "下单太频繁，请一分钟后再试")

    try:
        expected_cents = quote_payment_cents(payload.money, payload.product_id)
        product = credit_product_by_id(payload.product_id)
        money = await validate_product_purchase(
            user_id=user_id,
            product=product,
            money=payload.money,
            db=db,
        )
    except BillingError as exc:
        raise _translate_confirm_error(PaymentConfirmError(exc.detail, status_code=exc.status_code)) from exc
    except PaymentConfirmError as exc:
        raise _translate_confirm_error(exc) from exc

    if await _pending_orders_last_hour(db, user_id) >= MAX_PENDING_ORDERS_PER_HOUR:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "未支付的订单过多，请先完成支付或稍后再试")

    # The gateway accepts at most 32 characters.
    order_no = f"CC_{int(datetime.utcnow().timestamp())}_{secrets.token_hex(8)}"

    base = _public_base_url(request)
    notify_url = f"{base}/webhook/pay-notify"
    return_url = f"{base}/pay/return"  # the gateway appends its own query and rejects ours

    try:
        pay_url = build_epay_submit_url(
            out_trade_no=order_no,
            name=_gateway_product_name(product),
            money=money,
            pay_type=payload.pay_type,
            notify_url=notify_url,
            return_url=return_url,
        )
    except Exception as exc:
        logger.error("Failed to build epay submit URL for %s: %s", order_no, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "payment service unavailable") from exc

    order = PaymentOrder(
        id=generate_id("po_"),
        user_id=user_id,
        order_no=order_no,
        amount_rmb=money,
        add_balance_cents=expected_cents,
        product_id=product.id,
        catalog_version=CREDIT_CATALOG_VERSION,
        purchase_action=CREDIT_PURCHASE_ACTION,
        promised_credit_cents=expected_cents,
        status="pending",
        pay_url=pay_url,
        pay_type=payload.pay_type,
        gateway_pid=str(settings.epay_pid),
    )
    try:
        await attach_station_to_order(db, order, user_id)
    except Exception:
        logger.exception("failed to attach station snapshot to order %s", order_no)
    db.add(order)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "duplicate order") from exc

    logger.info(
        "Order created: %s user=%s rmb=%s cents=%d type=%s notify=%s return=%s",
        order_no, user_id, money, expected_cents, payload.pay_type, notify_url, return_url,
    )

    return OrderCreateResponse(
        order_no=order_no,
        pay_url=pay_url,
        amount_rmb=money,
        expected_cents=expected_cents,
    )


@router.post("/orders/confirm", response_model=OrderConfirmResponse)
async def confirm_order(
    payload: OrderConfirmRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    cached = await authenticate_user(request, db)
    user_id = cached.id

    if not await rate_limiter.allow(f"order_confirm:{user_id}", CONFIRM_RATE_LIMIT):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many confirm requests")

    payment_order = (
        await db.execute(select(PaymentOrder).where(PaymentOrder.order_no == payload.order_no))
    ).scalar_one_or_none()
    if not payment_order:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "order not found — create via /v1/orders/create first")
    if payment_order.user_id != user_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "order does not belong to this user")

    if payment_order.status == "confirmed":
        try:
            result = await confirm_paid_order(
                order_no=payment_order.order_no,
                money=payment_order.amount_rmb,
                trade_no=payment_order.trade_no or "",
                db=db,
            )
        except PaymentConfirmError as exc:
            raise _translate_confirm_error(exc) from exc
        return _response_from_confirm_result(await _attach_available_balance(result, db), "order already confirmed")

    result = await _confirm_polled_order(payload.order_no, db)
    message = "order already confirmed" if result.get("already_confirmed") else "recharge success"
    return _response_from_confirm_result(await _attach_available_balance(result, db), message)


@router.post("/orders/confirm-return", response_model=OrderConfirmResponse)
async def confirm_order_from_return(
    payload: OrderConfirmRequest,
    db: AsyncSession = Depends(get_db),
):
    result = await _confirm_order_with_signed_proof(payload, db)
    message = "order already confirmed" if result.get("already_confirmed") else "recharge success"
    return _response_from_confirm_result(await _attach_available_balance(result, db), message)

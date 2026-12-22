import asyncio
import logging
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .db import SessionLocal
from .distributed_state import LeaderLock
from .epay import epay_configured
from .models import PaymentOrder
from .payment import confirm_order_with_gateway

logger = logging.getLogger("coincoin.reconcile")


# Alipay/WeChat QR codes stop working after 2 hours, so an order still unpaid after
# this long is abandoned. A late payment can still be credited from any state.
EXPIRE_AFTER = timedelta(hours=3)


async def reconcile_once(max_orders: int = 50, lookback_hours: int = 72) -> int:
    """
    Best-effort background reconciliation:
    - Find recent pending orders created under the current gateway account
    - Credit the ones the gateway reports as paid, close the abandoned ones
    Returns number of orders confirmed (including "already confirmed" treated as success).
    """
    if not epay_configured():
        return 0
    now = datetime.utcnow()
    confirmed = 0

    async with SessionLocal() as db:  # type: AsyncSession
        rows = await db.execute(
            select(PaymentOrder.order_no, PaymentOrder.created_at)
            .where(PaymentOrder.status == "pending")
            .where(PaymentOrder.gateway_pid == str(settings.epay_pid))
            .where(PaymentOrder.created_at >= now - timedelta(hours=lookback_hours))
            .order_by(PaymentOrder.created_at.asc())
            .limit(max_orders)
        )
        orders = list(rows.all())

    for order_no, created_at in orders:
        # One session per order: a failed confirmation must release its row locks.
        async with SessionLocal() as db:
            try:
                await confirm_order_with_gateway(order_no, db)
                confirmed += 1
            except HTTPException as exc:
                if exc.status_code != 402:
                    logger.warning("reconcile: failed for order %s: %s", order_no, exc.detail)
                elif now - created_at.replace(tzinfo=None) >= EXPIRE_AFTER:
                    await db.execute(
                        update(PaymentOrder)
                        .where(PaymentOrder.order_no == order_no, PaymentOrder.status == "pending")
                        .values(status="expired")
                    )
                    await db.commit()
            except Exception as exc:
                logger.warning("reconcile: failed for order %s: %s", order_no, exc)

    return confirmed


async def reconcile_loop(interval_seconds: int = 300) -> None:
    """
    Periodically reconcile pending orders. This is a safety net for missed callbacks
    and for users closing the browser before the frontend confirms the payment.
    """
    interval = max(10, int(interval_seconds))
    # With several uvicorn workers only the lease holder queries the payment
    # provider; confirmation is idempotent (row lock + status check), so if
    # Redis is unavailable every worker runs it, as before.
    leader = LeaderLock("payment-reconcile", ttl_seconds=interval * 2 + 30) if settings.reconcile_leader_lock_enabled else None
    # Small startup delay so app can finish boot and DB can be ready.
    await asyncio.sleep(2)
    try:
        while True:
            try:
                if leader is None or await leader.acquire():
                    n = await reconcile_once()
                    if n:
                        logger.info("reconcile: confirmed %d pending order(s)", n)
            except Exception as e:
                logger.warning("reconcile loop error: %s", e)
            await asyncio.sleep(interval)
    finally:
        if leader is not None:
            await leader.release()

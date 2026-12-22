import inspect
import logging
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from fastapi import HTTPException
from starlette.requests import Request

import app.epay as epay_module
import app.main as main_module
import app.payment as payment_module
import app.payment_common as payment_common_module
import app.reconcile as reconcile_module
import app.webhook as webhook_module
from app.config import settings
from app.models import PaymentOrder
from app.schemas import OrderConfirmRequest, OrderCreateRequest

REAL_ASYNC_CLIENT = httpx.AsyncClient
PID = "2026000000000001"
KEY = "k" * 32
ORDER_NO = "CC_1_0123456789abcdef"


def _request(query: dict | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "server": ("coincoin.test", 443),
            "path": "/",
            "headers": [],
            "query_string": urlencode(query or {}).encode(),
        }
    )


def _callback(**overrides) -> dict:
    params = {
        "pid": PID,
        "name": "S API 调用额度 399元档",
        "money": "399.00",
        "out_trade_no": ORDER_NO,
        "trade_no": "2026122300001",
        "param": "",
        "trade_status": "TRADE_SUCCESS",
        "type": "alipay",
        **overrides,
    }
    params["sign"] = epay_module.generate_epay_sign(params, key=KEY)
    params["sign_type"] = "MD5"
    return params


def _gateway_order(**overrides) -> dict:
    """Shape returned by ZPAY's api.php?act=order."""
    return {
        "code": 1,
        "msg": "查询订单号成功！",
        "status": 1,
        "money": "399.00",
        "out_trade_no": ORDER_NO,
        "trade_no": "2026122300001",
        "type": "alipay",
        "pid": PID,
        **overrides,
    }


class _DB:
    def __init__(self, pending=0):
        self.pending = pending
        self.added = []
        self.executed = []
        self.commits = 0

    async def scalar(self, _query):
        return self.pending

    async def execute(self, query):
        self.executed.append(query)
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


class ZpayTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in {
            "epay_pid": PID,
            "epay_key": KEY,
            "epay_api_url": "https://pay.test",
            "epay_site_name": "S",
            "epay_pay_types": "alipay",
            "self_base_url": "https://coincoin.test",
        }.items():
            self._start(patch.object(settings, name, value))

    def _start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _gateway(self, handler):
        self._start(
            patch.object(
                epay_module.httpx,
                "AsyncClient",
                lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
            )
        )

    def _gateway_json(self, payload):
        self._gateway(lambda _request: httpx.Response(200, json=payload))


class CreateOrderTests(ZpayTestCase):
    def setUp(self):
        super().setUp()
        self._start(patch.object(payment_module, "authenticate_user", AsyncMock(return_value=SimpleNamespace(id="u"))))
        self._start(patch.object(payment_module, "attach_station_to_order", AsyncMock()))
        self._start(patch.object(payment_module.rate_limiter, "allow", AsyncMock(return_value=True)))

    async def _create(self, db=None, **fields):
        payload = OrderCreateRequest(**{"money": "399.00", "product_id": "credit_pro", **fields})
        return await payment_module.create_order(payload, _request(), db or _DB())

    async def test_client_text_cannot_turn_a_submit_signature_into_a_paid_callback(self):
        injected = f"X&out_trade_no={ORDER_NO}&pid={PID}&trade_no=FAKE&trade_status=TRADE_SUCCESS&type=alipay"
        created = await self._create(name=injected)
        submitted = {k: v[0] for k, v in parse_qs(urlparse(created.pay_url).query).items()}
        self.assertEqual(submitted["name"], "S API 调用额度 399元档")

        # Even a signature over such text must not be accepted as a callback.
        signed = {**submitted, "name": injected}
        signature = epay_module.generate_epay_sign(signed)
        tail = "&".join(f"{k}={submitted[k]}" for k in ("notify_url", "out_trade_no", "pid", "return_url", "type"))
        forged = {
            "money": "399.00", "name": "X", "out_trade_no": ORDER_NO, "pid": PID, "trade_no": "FAKE",
            "trade_status": "TRADE_SUCCESS", "type": f"alipay&{tail}", "sign": signature, "sign_type": "MD5",
        }
        self.assertTrue(epay_module.verify_epay_sign(forged), "the forgery must be a real signature collision")
        with patch.object(webhook_module, "confirm_order_with_gateway", AsyncMock()) as confirm:
            response = await webhook_module._handle_pay_notify(_request(forged), _DB())
        self.assertEqual(response.status_code, 400)
        confirm.assert_not_awaited()

    async def test_order_fits_gateway_limits_and_records_its_account(self):
        db = _DB()
        created = await self._create(db=db)
        submitted = parse_qs(urlparse(created.pay_url).query)
        order = db.added[0]

        self.assertLessEqual(len(order.order_no), 32)
        self.assertLessEqual(len(created.pay_url), PaymentOrder.__table__.c.pay_url.type.length)
        self.assertEqual(submitted["return_url"], ["https://coincoin.test/pay/return"])
        self.assertEqual(submitted["notify_url"], ["https://coincoin.test/webhook/pay-notify"])
        self.assertEqual((order.gateway_pid, order.pay_type), (PID, "alipay"))

    async def test_rejects_methods_not_enabled_at_the_gateway(self):
        for pay_type in ("wxpay", "alipay&trade_status=TRADE_SUCCESS", ""):
            with self.subTest(pay_type=pay_type), self.assertRaises(HTTPException) as caught:
                await self._create(pay_type=pay_type)
            self.assertEqual(caught.exception.status_code, 400)
        with patch.object(settings, "epay_pay_types", "alipay, wxpay"):
            created = await self._create(pay_type="wxpay")
        self.assertIn("type=wxpay", created.pay_url)

    async def test_caps_unpaid_orders(self):
        db = _DB(pending=payment_module.MAX_PENDING_ORDERS_PER_HOUR)
        with self.assertRaises(HTTPException) as caught:
            await self._create(db=db)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(db.added, [])


class GatewayLookupTests(ZpayTestCase):
    async def test_paid_order_uses_get_with_credentials(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json=_gateway_order())

        self._gateway(handler)
        paid = await epay_module.fetch_paid_order(ORDER_NO)

        self.assertEqual((paid.trade_no, paid.money), ("2026122300001", "399.00"))
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(
            dict(seen[0].url.params), {"act": "order", "pid": PID, "key": KEY, "out_trade_no": ORDER_NO}
        )

    async def test_unpaid_and_unopened_orders_are_unpaid(self):
        for payload in (
            _gateway_order(status=0, trade_no=None),
            {"code": 0, "msg": "订单编号不存在"},
        ):
            with self.subTest(payload=payload):
                self._gateway_json(payload)
                with self.assertRaises(epay_module.EpayOrderUnpaidError):
                    await epay_module.fetch_paid_order(ORDER_NO)

    async def test_untrustworthy_answers_never_count_as_paid(self):
        for payload in (
            _gateway_order(pid="other"),
            _gateway_order(out_trade_no="CC_other"),
            _gateway_order(trade_no=None),
            _gateway_order(money=""),
            _gateway_order(money="abc"),
            _gateway_order(code=0, msg="商户pid不存在或key错误，请检查"),
            [],
        ):
            with self.subTest(payload=payload):
                self._gateway_json(payload)
                with self.assertRaises(epay_module.EpayGatewayError):
                    await epay_module.fetch_paid_order(ORDER_NO)

        def unreachable(_request):
            raise httpx.ConnectError("down")

        for handler in (
            unreachable,
            lambda _request: httpx.Response(404, text="not found"),
            lambda _request: httpx.Response(200, text="<html>"),
        ):
            self._gateway(handler)
            with self.assertRaises(epay_module.EpayGatewayError):
                await epay_module.fetch_paid_order(ORDER_NO)

    def test_merchant_key_is_removed_from_request_logs(self):
        with self.assertLogs("httpx", level="INFO") as logs:
            logging.getLogger("httpx").addFilter(epay_module.GatewayKeyLogFilter())
            logging.getLogger("httpx").info(
                'HTTP Request: %s %s "%s"', "GET", f"https://pay.test/api.php?act=order&key={KEY}&out_trade_no=1", "200"
            )
        self.assertNotIn(KEY, logs.output[0])
        self.assertIn("key=***&out_trade_no=1", logs.output[0])
        self.assertTrue(
            any(isinstance(f, epay_module.GatewayKeyLogFilter) for f in logging.getLogger("httpx").filters),
            main_module.__name__,
        )


class CallbackTests(ZpayTestCase):
    async def _notify(self, params):
        with patch.object(payment_module, "confirm_paid_order", AsyncMock(return_value={})) as confirm:
            response = await webhook_module._handle_pay_notify(_request(params), _DB())
        return response, confirm

    async def test_valid_callback_credits_the_amount_the_gateway_reports(self):
        self._gateway_json(_gateway_order())
        response, confirm = await self._notify(_callback())

        self.assertEqual((response.status_code, response.body), (200, b"success"))
        kwargs = confirm.await_args.kwargs
        self.assertEqual(
            (kwargs["order_no"], kwargs["money"], kwargs["trade_no"]), (ORDER_NO, "399.00", "2026122300001")
        )

    async def test_correctly_signed_callback_is_not_enough_when_gateway_says_unpaid(self):
        self._gateway_json(_gateway_order(status=0, trade_no=None))
        response, confirm = await self._notify(_callback())
        self.assertNotEqual(response.body, b"success")
        confirm.assert_not_awaited()

    async def test_gateway_outage_asks_for_a_retry(self):
        self._gateway(lambda _request: httpx.Response(502))
        response, confirm = await self._notify(_callback())
        self.assertEqual((response.status_code, response.body), (502, b"fail"))
        confirm.assert_not_awaited()

    async def test_rejects_bad_callbacks_before_asking_the_gateway(self):
        tampered = {**_callback(), "money": "0.01"}
        for name, params in {
            "tampered": tampered,
            "unsigned": {**_callback(), "sign": ""},
            "wrong merchant": _callback(pid="other"),
            "not successful": _callback(trade_status="WAIT_BUYER_PAY"),
            "order only in unsigned field": {**_callback(out_trade_no=""), "order_no": ORDER_NO},
        }.items():
            with self.subTest(name), patch.object(webhook_module, "confirm_order_with_gateway", AsyncMock()) as confirm:
                response = await webhook_module._handle_pay_notify(_request(params), _DB())
                self.assertEqual((response.status_code, response.body), (400, b"fail"))
                confirm.assert_not_awaited()

    async def test_signed_return_page_also_needs_the_gateway(self):
        self._gateway_json(_gateway_order(status=0, trade_no=None))
        payload = OrderConfirmRequest(
            order_no=ORDER_NO, proof_url="https://coincoin.test/pay/return?" + urlencode(_callback())
        )
        with (
            patch.object(payment_module.rate_limiter, "allow", AsyncMock(return_value=True)),
            self.assertRaises(HTTPException) as caught,
        ):
            await payment_module.confirm_order_from_return(payload, _DB())
        self.assertEqual(caught.exception.status_code, 402)

    async def test_polling_is_throttled_before_reaching_the_gateway(self):
        with (
            patch.object(payment_module.rate_limiter, "allow", AsyncMock(return_value=False)),
            patch.object(payment_module, "fetch_paid_order", AsyncMock()) as lookup,
            self.assertRaises(HTTPException) as caught,
        ):
            await payment_module._confirm_polled_order(ORDER_NO, _DB())
        self.assertEqual(caught.exception.status_code, 402)
        lookup.assert_not_awaited()


class ConfirmAndReconcileTests(ZpayTestCase):
    async def test_locked_order_read_replaces_the_copy_loaded_before_the_lookup(self):
        db = _DB()
        with self.assertRaises(payment_common_module.PaymentConfirmError):
            await payment_common_module.confirm_paid_order(
                order_no=ORDER_NO, money="399.00", trade_no="t", db=db
            )
        self.assertTrue(db.executed[0].get_execution_options().get("populate_existing"))
        self.assertIsNotNone(db.executed[0]._for_update_arg)

    async def _reconcile(self, orders, outcomes):
        sessions = []

        class Session(_DB):
            async def __aenter__(self):
                sessions.append(self)
                return self

            async def __aexit__(self, *_exc):
                return False

            async def execute(self, query):
                self.executed.append(query)
                return SimpleNamespace(all=lambda: orders)

        with (
            patch.object(reconcile_module, "SessionLocal", Session),
            patch.object(reconcile_module, "confirm_order_with_gateway", AsyncMock(side_effect=outcomes)),
        ):
            return await reconcile_module.reconcile_once(), sessions

    async def test_reconcile_credits_paid_and_closes_only_abandoned_orders(self):
        now = datetime.utcnow()
        orders = [("paid", now), ("fresh", now), ("old", now - timedelta(hours=4)), ("old_unknown", now - timedelta(hours=4))]
        confirmed, sessions = await self._reconcile(
            orders, [{}, HTTPException(402), HTTPException(402), HTTPException(502)]
        )

        self.assertEqual(confirmed, 1)
        listing, paid, fresh, old, old_unknown = sessions
        self.assertIn(PID, listing.executed[0].compile().params.values())
        self.assertEqual([len(s.executed) for s in (paid, fresh, old, old_unknown)], [0, 0, 1, 0])
        params = old.executed[0].compile().params
        self.assertEqual((params["status"], params["status_1"]), ("expired", "pending"))
        self.assertEqual(old.commits, 1)

    async def test_reconcile_does_nothing_without_a_gateway(self):
        with patch.object(settings, "epay_key", ""):
            self.assertEqual(await self._reconcile([("x", datetime.utcnow())], []), (0, []))

    def test_new_order_columns_are_migrated(self):
        source = inspect.getsource(main_module._run_migrations)
        for column in ("pay_type", "gateway_pid"):
            self.assertIn(column, PaymentOrder.__table__.columns)
            self.assertIn(f'("coincoin_payment_orders", "{column}"', source)


class LegacyRechargeSecretTests(unittest.TestCase):
    def _verify(self, secret, token):
        request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
        with patch.object(settings, "webhook_secret", secret):
            webhook_module.verify_webhook_secret(request)

    def test_default_or_wrong_secret_is_refused(self):
        self._verify("a-real-secret", "a-real-secret")
        for secret, token in (
            ("a-real-secret", "nope"),
            ("", ""),
            (webhook_module.DEFAULT_WEBHOOK_SECRET, webhook_module.DEFAULT_WEBHOOK_SECRET),
        ):
            with self.subTest(secret=secret), self.assertRaises(HTTPException) as caught:
                self._verify(secret, token)
            self.assertEqual(caught.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()

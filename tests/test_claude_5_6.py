import os
import unittest
from pathlib import Path

os.environ.setdefault("COINCOIN_DATABASE_URL", "mysql://test@127.0.0.1:3306/test")

from app.channel_router import ModelChannelRouteSnapshot, ProviderChannelSnapshot, channel_router
from app.config import settings
from app.router import ModelCapabilityError, registry
from app.usage_buffer import calculate_token_cost, extract_total_input_tokens

ROOT = Path(__file__).resolve().parents[1]

# model id -> (base input, base output) in cents per million tokens
BASE_PRICES = {
    "claude-opus-5-6": (400, 2000),
    "claude-sonnet-5-6": (200, 1000),
}


class Claude56CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        settings.model_catalog_json = ""
        registry.set_runtime_pricing_overrides({}, version=1)
        registry._initialized = False
        registry.init_from_settings()

    def tearDown(self) -> None:
        channel_router.clear_snapshot()
        registry.clear_runtime_pricing_overrides()
        registry._initialized = False

    def test_checked_in_entries_use_native_route_and_fourfold_pricing(self) -> None:
        for model_id, (base_input, base_output) in BASE_PRICES.items():
            with self.subTest(model=model_id):
                model = registry.get_public_model(model_id)
                self.assertIsNotNone(model)
                self.assertEqual(model.owned_by, "anthropic")
                self.assertEqual(model.provider_model, model_id)
                self.assertEqual(model.upstream_model, model_id)
                self.assertEqual(model.routing_mode, "route_only")
                self.assertEqual(model.delivery_lane, "route_only")
                self.assertEqual(model.capabilities, ("chat/completions",))
                self.assertEqual(model.auth_style, "x-api-key")
                self.assertEqual(model.billable_sku, f"{model_id}-text")
                self.assertEqual(model.base_price_input_per_million, base_input)
                self.assertEqual(model.base_price_output_per_million, base_output)
                # Every Claude public model retails at 4x the official base price.
                self.assertEqual(model.model_multiplier, 4.0)
                self.assertEqual(model.output_multiplier, 1.0)
                self.assertEqual(model.price_input_per_million, base_input * 4)
                self.assertEqual(model.price_output_per_million, base_output * 4)
                # Official cache read is 0.05x and 5m cache write 1.25x of input.
                self.assertAlmostEqual(model.effective_cached_input_per_million, base_input * 4 * 0.05)
                self.assertAlmostEqual(model.effective_cache_creation_input_per_million, base_input * 4 * 1.25)
                self.assertEqual(model.context_pricing_tiers, ())
                self.assertEqual(model.metadata["provider_protocol"], "anthropic_messages")
                self.assertEqual(model.metadata["context_length"], 1_000_000)
                self.assertEqual(model.metadata["max_completion_tokens"], 128_000)
                self.assertTrue(model.metadata["thinking"]["always_on"])
                self.assertEqual(model.metadata["thinking"]["default_effort"], "medium")

    def test_requires_active_anthropic_route(self) -> None:
        for model_id in BASE_PRICES:
            for endpoint in ("chat/completions", "responses"):
                with self.subTest(model=model_id, endpoint=endpoint), self.assertRaises(ModelCapabilityError):
                    registry.resolve_public_model(model_id, endpoint)

    def test_resolves_through_anthropic_channel_route(self) -> None:
        channel_router.set_snapshot(
            [
                ProviderChannelSnapshot(
                    channel_id="ch_anthropic",
                    provider_platform="anthropic",
                    channel_type="anthropic_compatible",
                    base_url="https://anthropic-relay.example",
                    api_key="anthropic-key",
                    auth_style="x-api-key",
                    priority=0,
                    capabilities=("chat/completions",),
                )
            ],
            [
                ModelChannelRouteSnapshot(
                    route_id=f"mcr_{model_id}",
                    public_model_id=model_id,
                    endpoint="chat/completions",
                    channel_id="ch_anthropic",
                    upstream_model=model_id,
                    transform_profile="anthropic_messages",
                )
                for model_id in BASE_PRICES
            ],
        )
        for model_id in BASE_PRICES:
            with self.subTest(model=model_id):
                resolved = registry.resolve_public_model(model_id, "chat/completions")
                self.assertEqual(resolved.backend.channel_id, "ch_anthropic")
                self.assertEqual(resolved.backend.channel_type, "anthropic_compatible")
                self.assertEqual(resolved.backend.transform_profile, "anthropic_messages")
                self.assertEqual(resolved.backend.model_id, model_id)
        # 5.6 routes must not make the 5.5 models routable.
        for older in ("claude-opus-5-5", "claude-sonnet-5-5"):
            with self.subTest(model=older), self.assertRaises(ModelCapabilityError):
                registry.resolve_public_model(older, "chat/completions")

    def test_cost_uses_token_and_cache_prices(self) -> None:
        usage = {"input_tokens": 300_000, "cache_read_input_tokens": 600_000, "cache_creation_input_tokens": 50_000}
        # Retail card in cents per million: input, cache read, cache write, output.
        cards = {"claude-opus-5-6": (1600, 80, 2000, 8000), "claude-sonnet-5-6": (800, 40, 1000, 4000)}
        for model_id, (price_in, price_read, price_write, price_out) in cards.items():
            with self.subTest(model=model_id):
                model = registry.get_public_model(model_id)
                cents, details = calculate_token_cost(
                    extract_total_input_tokens(usage),
                    20_000,
                    cached_tokens=usage["cache_read_input_tokens"],
                    cache_creation_tokens=usage["cache_creation_input_tokens"],
                    price_input_per_million=model.price_input_per_million,
                    price_output_per_million=model.price_output_per_million,
                    cached_price_input_per_million=model.effective_cached_input_per_million,
                    cache_creation_price_input_per_million=model.effective_cache_creation_input_per_million,
                    context_pricing_tiers=model.context_pricing_tiers,
                )
                self.assertEqual(details["tier"], "standard")
                self.assertAlmostEqual(
                    cents,
                    (300_000 * price_in + 600_000 * price_read + 50_000 * price_write + 20_000 * price_out) / 1_000_000,
                )

    def test_web_fallback_lists_both_models(self) -> None:
        client = (ROOT / "coincoin-web" / "src" / "api" / "client.js").read_text(encoding="utf-8")
        for model_id in BASE_PRICES:
            self.assertIn(f"{{ id: '{model_id}'", client)


if __name__ == "__main__":
    unittest.main()

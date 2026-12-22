import json
import unittest
from pathlib import Path

IMAGE_CAPABILITIES = {"images/generations", "images/edits"}
EMBEDDING_CAPABILITIES = {"embeddings"}
TEXT_CAPABILITIES = {"chat/completions", "responses"}
VIDEO_CAPABILITIES = {"videos/generations"}
FIXED_TEXT_PRICE = (500, 3000)
CHEAP_TEXT_PRICE = (75, 450)
CLAUDE_OPUS_PRICE = (500, 2500)
CLAUDE_OPUS_55_PRICE = (400, 2000)
CLAUDE_OPUS_56_PRICE = (400, 2000)
CLAUDE_SONNET_56_PRICE = (200, 1000)
CLAUDE_SONNET_PRICE = (300, 1500)
CLAUDE_HAIKU_PRICE = (100, 500)
CLAUDE_FABLE_PRICE = (1000, 5000)
CLAUDE_FABLE_52_PRICE = (800, 4000)
FIXED_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_PRICE_INPUT_PER_MILLION:-500}"
FIXED_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_PRICE_OUTPUT_PER_MILLION:-3000}"
CHEAP_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CHEAP_PRICE_INPUT:-${COINCOIN_GPT_54_MINI_INPUT_PRICE:-75}}"
CHEAP_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CHEAP_PRICE_OUTPUT:-${COINCOIN_GPT_54_MINI_OUTPUT_PRICE:-450}}"
CLAUDE_OPUS_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_OPUS_INPUT_PRICE:-500}"
CLAUDE_OPUS_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_OPUS_OUTPUT_PRICE:-2500}"
CLAUDE_OPUS_55_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_OPUS_55_INPUT_PRICE:-400}"
CLAUDE_OPUS_55_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_OPUS_55_OUTPUT_PRICE:-2000}"
CLAUDE_SONNET_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_SONNET_INPUT_PRICE:-300}"
CLAUDE_SONNET_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_SONNET_OUTPUT_PRICE:-1500}"
CLAUDE_HAIKU_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_HAIKU_INPUT_PRICE:-100}"
CLAUDE_HAIKU_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_HAIKU_OUTPUT_PRICE:-500}"
CLAUDE_FABLE_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_FABLE_INPUT_PRICE:-1000}"
CLAUDE_FABLE_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_FABLE_OUTPUT_PRICE:-5000}"
CLAUDE_FABLE_52_INPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_FABLE_52_INPUT_PRICE:-800}"
CLAUDE_FABLE_52_OUTPUT_PRICE_PLACEHOLDER = "${COINCOIN_CLAUDE_FABLE_52_OUTPUT_PRICE:-4000}"
CLAUDE_OPUS_ALIASES = {
    "claude-opus-4-8",
    "claude-opus-4.8",
    "claude-opus-4-7",
    "claude-opus-4.7",
    "claude-opus-4-6",
    "claude-opus-4.6",
    "claude-opus-4.5",
    "best",
    "default",
    "opus[1m]",
    "opusplan",
}
CLAUDE_SONNET_ALIASES = {
    "claude-sonnet-4-6",
    "claude-sonnet-4.6",
    "claude-sonnet-4.5",
    "claude-sonnet-4",
    "sonnet[1m]",
}
CLAUDE_HAIKU_ALIASES = {
    "claude-haiku-4-5",
    "claude-haiku-4.5",
    "claude-haiku-4-5-20251001",
}
OFFICIAL_DEFAULT_TEXT_PRICES = {
    "${COINCOIN_FIXED_MODEL}": FIXED_TEXT_PRICE,
    "gpt-5.5": FIXED_TEXT_PRICE,
    "gpt-5.6": FIXED_TEXT_PRICE,
    "gpt-5.6-sol": FIXED_TEXT_PRICE,
    "gpt-5.6-terra": (200, 1200),
    "gpt-5.6-luna": (20, 120),
    "gpt-6-sol": (200, 1000),
    "gpt-6-luna": (10, 50),
    "gpt-6.1-sol": (200, 1000),
    "gpt-6.1-terra": (100, 500),
    "gpt-6.2-astra": (800, 4000),
    "gpt-6.2-sol": (200, 1000),
    "gpt-6.3-astra": (800, 4000),
    "deepseek-v4-pro": (44, 87),
    "deepseek-v4-flash": (14, 28),
    "claude-fable-5-2": CLAUDE_FABLE_52_PRICE,
    "claude-fable-5-1": CLAUDE_FABLE_PRICE,
    "claude-fable-5": CLAUDE_FABLE_PRICE,
    "claude-opus-5": CLAUDE_OPUS_PRICE,
    "claude-opus-5-6": CLAUDE_OPUS_56_PRICE,
    "claude-sonnet-5-6": CLAUDE_SONNET_56_PRICE,
    "claude-opus-5-5": CLAUDE_OPUS_55_PRICE,
    "claude-opus-4-8": CLAUDE_OPUS_PRICE,
    "claude-opus-4.8": CLAUDE_OPUS_PRICE,
    "claude-opus-4-7": CLAUDE_OPUS_PRICE,
    "claude-opus-4.7": CLAUDE_OPUS_PRICE,
    "claude-opus-4-6": CLAUDE_OPUS_PRICE,
    "claude-opus-4.6": CLAUDE_OPUS_PRICE,
    "claude-opus-4.5": CLAUDE_OPUS_PRICE,
    "claude-sonnet-4-6": CLAUDE_SONNET_PRICE,
    "claude-sonnet-4.6": CLAUDE_SONNET_PRICE,
    "claude-sonnet-4.5": CLAUDE_SONNET_PRICE,
    "claude-sonnet-4": CLAUDE_SONNET_PRICE,
    "claude-haiku-4-5": CLAUDE_HAIKU_PRICE,
    "claude-haiku-4.5": CLAUDE_HAIKU_PRICE,
    "claude-haiku-4-5-20251001": CLAUDE_HAIKU_PRICE,
    "best": CLAUDE_OPUS_PRICE,
    "default": CLAUDE_OPUS_PRICE,
    "opus[1m]": CLAUDE_OPUS_PRICE,
    "sonnet[1m]": CLAUDE_SONNET_PRICE,
    "opusplan": CLAUDE_OPUS_PRICE,
    "${COINCOIN_EMBEDDING_MODEL:-text-embedding-3-small}": (2, 0),
    "gemini-balanced": (10, 40),
    "gemini-fast": (30, 250),
    "gemini-reasoning": (125, 1000),
    "vertex-gemini-2.5-flash-lite": (10, 40),
    "vertex-gemini-2.5-flash": (30, 250),
    "vertex-gemini-2.5-pro": (125, 1000),
    "vertex-gemini-3.1-flash-lite-preview": (10, 40),
    "vertex-gemini-3-flash-preview": (50, 300),
    "vertex-gemini-3.1-pro-preview": (125, 1000),
    "gemini-4-neon": (300, 1500),
    "gemini-4-hydrogen": (150, 750),
    "gemini-4-carbon": (200, 1000),
    "gemini-4-argon": (400, 2000),
    "gemini-3.8-flash": (75, 375),
}
OFFICIAL_DEFAULT_IMAGE_PRICES = {
    "${COINCOIN_IMAGE_MODEL:-gpt-image-2}": 5.3,
    "gpt-image-2.5": 80,
    "gemini-image": 6.7,
    "gemini-3.1-flash-image": 6.7,
    "vertex-gemini-2.5-flash-image": 6.7,
    "vertex-gemini-3.1-flash-image-preview": 6.7,
}
OFFICIAL_DEFAULT_VIDEO_PRICES = {
    "seedance-v2-720p": 98,
    "seedance-v2-720p-video": 112,
    "seedance-v2-1080p": 224,
    "seedance-v2-1080p-video": 280,
}


def _placeholder_default(value):
    if not isinstance(value, str):
        return value
    marker = ":-"
    if marker not in value or not value.endswith("}"):
        return value
    default = value.rsplit(marker, 1)[1][:-1]
    while isinstance(default, str) and default.endswith("}") and default.count("${") < default.count("}"):
        default = default[:-1]
    return default


class GatewayCatalogSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        catalog_path = repo_root / "config" / "model_catalog.json"
        if not catalog_path.exists():
            catalog_path = repo_root.parent / "coincoin-proxy" / "config" / "model_catalog.json"

        cls.catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        cls.direct_models = [
            item
            for item in (cls.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("routing_mode") == "direct"
        ]
        cls.gateway_models = [
            item
            for item in cls.direct_models
            if item.get("delivery_lane") == "gateway"
        ]
        cls.cpa_gemini_models = [
            item
            for item in cls.direct_models
            if item.get("delivery_lane") == "cpa_gemini"
        ]
        cls.upstream_direct_models = [
            item
            for item in cls.direct_models
            if item.get("delivery_lane") == "upstream_direct"
        ]

    def test_gateway_lane_is_not_used_for_public_gemini(self) -> None:
        google_gateway_aliases = sorted(
            model["id"]
            for model in self.gateway_models
            if model.get("owned_by") == "google" or model.get("provider_name") == "Google"
        )
        self.assertEqual(google_gateway_aliases, [])

    def test_direct_public_models_only_use_supported_delivery_lanes(self) -> None:
        invalid_models = sorted(
            model["id"]
            for model in self.direct_models
            if model.get("delivery_lane") not in {"gateway", "cpa_gemini", "upstream_direct", "kiro_go", "route_only"}
        )
        self.assertEqual(invalid_models, [])

    def test_grok_46_catalog_contract_is_route_only_and_uses_distinct_sku(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        model = public_models["grok-4.6"]
        self.assertEqual(model.get("owned_by"), "xai")
        self.assertEqual(model.get("provider_model"), "grok-4.6")
        self.assertEqual(model.get("upstream_model"), "grok-4.6")
        self.assertEqual(model.get("routing_mode"), "route_only")
        self.assertEqual(model.get("delivery_lane"), "route_only")
        self.assertEqual(set(model.get("capabilities") or []), TEXT_CAPABILITIES)
        self.assertEqual(model.get("billable_sku"), "xai-grok-4.6-text")
        self.assertEqual(model.get("price_input_per_million"), 500)
        self.assertEqual(model.get("price_output_per_million"), 3000)
        metadata = model.get("metadata") or {}
        self.assertEqual(metadata.get("display_name"), "Grok 4.6")
        self.assertEqual(metadata.get("version"), "grok-4.6")

    def test_default_models_exist_and_match_capabilities(self) -> None:
        public_models = {
            _placeholder_default(item["id"]): item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        default_text_model = self.catalog.get("default_text_model")
        default_image_model = self.catalog.get("default_image_model")
        default_video_model = self.catalog.get("default_video_model")

        self.assertIn(default_text_model, public_models)
        self.assertIn("chat/completions", public_models[default_text_model].get("capabilities") or [])
        self.assertIn(default_image_model, public_models)
        self.assertIn("images/generations", public_models[default_image_model].get("capabilities") or [])
        self.assertIn(default_video_model, public_models)
        self.assertIn("videos/generations", public_models[default_video_model].get("capabilities") or [])

    def test_gpt_image_25_uses_upstream_per_image_billing_contract(self) -> None:
        model = next(item for item in self.catalog["models"] if item.get("id") == "gpt-image-2.5")
        self.assertEqual(model.get("provider_model"), "${COINCOIN_IMAGE_25_MODEL:-gpt-image-2.5}")
        self.assertEqual(model.get("upstream_model"), "${COINCOIN_IMAGE_25_MODEL:-gpt-image-2.5}")
        self.assertEqual(model.get("metadata", {}).get("upstream_billing_mode"), "per_image")
        self.assertEqual(model.get("metadata", {}).get("official_price_checked_at"), "2026-09-22")

    def test_retired_gpt_aliases_are_absent(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        retired = {
            "gpt-5", "gpt-5.1", "gpt-5.1-codex", "gpt-5.1-codex-mini", "gpt-5.1-codex-max",
            "gpt-5.2", "gpt-5.2-codex", "gpt-5.3-codex", "gpt-5.3-codex-spark",
            "gpt-5.4", "gpt-5.4-mini", "gpt-5-codex", "gpt-5-codex-mini",
        }
        self.assertTrue(retired.isdisjoint(public_models))

    def test_gpt_5_6_family_stays_public_for_provider_routes(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        expected_provider_models = {
            "gpt-5.6": "gpt-5.6-sol",
            "gpt-5.6-sol": "gpt-5.6-sol",
            "gpt-5.6-terra": "gpt-5.6-terra",
            "gpt-5.6-luna": "gpt-5.6-luna",
        }
        for public_id, provider_model in expected_provider_models.items():
            with self.subTest(model=public_id):
                model = public_models[public_id]
                self.assertEqual(model.get("provider_model"), provider_model)
                self.assertEqual(model.get("routing_mode"), "legacy_auto")
                self.assertEqual(model.get("delivery_lane"), "legacy")
                self.assertIn("chat/completions", model.get("capabilities") or [])
                self.assertIn("responses", model.get("capabilities") or [])
                pricing = model.get("pricing") or {}
                self.assertEqual(pricing.get("cache_creation_multiplier"), 1.25)

    def test_gpt_6_sol_and_luna_use_legacy_provider_routes(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        for model_id, expected_prices in {
            "gpt-6-sol": (200, 1000),
            "gpt-6-luna": (10, 50),
        }.items():
            with self.subTest(model=model_id):
                model = public_models[model_id]
                self.assertEqual(model.get("provider_model"), model_id)
                self.assertEqual(model.get("routing_mode"), "legacy_auto")
                self.assertEqual(model.get("delivery_lane"), "legacy")
                self.assertEqual(set(model.get("capabilities") or []), TEXT_CAPABILITIES)
                self.assertEqual(model.get("billable_sku"), f"legacy-{model_id}-text")
                self.assertEqual(
                    (
                        int(_placeholder_default(model.get("price_input_per_million"))),
                        int(_placeholder_default(model.get("price_output_per_million"))),
                    ),
                    expected_prices,
                )
                self.assertEqual((model.get("pricing") or {}).get("cache_creation_multiplier"), 1.25)
                metadata = model.get("metadata") or {}
                self.assertEqual(metadata.get("context_length"), 1_050_000)
                self.assertEqual(metadata.get("max_completion_tokens"), 128_000)

    def test_claude_compat_aliases_use_official_claude_price_defaults(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        for model_id in ("claude-fable-5-1", "claude-fable-5"):
            with self.subTest(model=model_id):
                fable = public_models[model_id]
                self.assertEqual(fable.get("provider_model"), model_id)
                self.assertEqual(fable.get("upstream_model"), model_id)
                self.assertEqual(fable.get("routing_mode"), "route_only")
                self.assertEqual(fable.get("delivery_lane"), "route_only")
                self.assertNotIn("upstream_url", fable)
                self.assertNotIn("api_key", fable)
                self.assertEqual(fable.get("auth_style"), "x-api-key")
                self.assertEqual(fable.get("price_input_per_million"), CLAUDE_FABLE_INPUT_PRICE_PLACEHOLDER)
                self.assertEqual(fable.get("price_output_per_million"), CLAUDE_FABLE_OUTPUT_PRICE_PLACEHOLDER)

        fable_5_2 = public_models["claude-fable-5-2"]
        self.assertEqual(fable_5_2.get("provider_model"), "claude-fable-5-2")
        self.assertEqual(fable_5_2.get("upstream_model"), "claude-fable-5-2")
        self.assertEqual(fable_5_2.get("routing_mode"), "route_only")
        self.assertEqual(fable_5_2.get("delivery_lane"), "route_only")
        self.assertEqual(fable_5_2.get("capabilities"), ["chat/completions"])
        self.assertNotIn("upstream_url", fable_5_2)
        self.assertNotIn("api_key", fable_5_2)
        self.assertEqual(fable_5_2.get("auth_style"), "x-api-key")
        self.assertEqual(fable_5_2.get("price_input_per_million"), CLAUDE_FABLE_52_INPUT_PRICE_PLACEHOLDER)
        self.assertEqual(fable_5_2.get("price_output_per_million"), CLAUDE_FABLE_52_OUTPUT_PRICE_PLACEHOLDER)
        self.assertEqual(fable_5_2.get("billable_sku"), "claude-fable-5-2-text")
        self.assertEqual((fable_5_2.get("pricing") or {}).get("model_multiplier"), 4.0)
        self.assertEqual((fable_5_2.get("pricing") or {}).get("output_multiplier"), 1.0)
        self.assertEqual((fable_5_2.get("pricing") or {}).get("cache_read_multiplier"), 0.025)
        self.assertEqual((fable_5_2.get("pricing") or {}).get("cache_creation_multiplier"), 1.25)
        self.assertEqual((fable_5_2.get("metadata") or {}).get("provider_protocol"), "anthropic_messages")
        self.assertEqual((fable_5_2.get("metadata") or {}).get("context_length"), 1_000_000)
        self.assertEqual((fable_5_2.get("metadata") or {}).get("max_completion_tokens"), 128_000)

        fable_5_1 = public_models["claude-fable-5-1"]
        self.assertEqual(fable_5_1.get("billable_sku"), "claude-fable-5-1-text")
        self.assertEqual(fable_5_1.get("pricing", {}).get("cache_read_multiplier"), 0.025)
        self.assertEqual(fable_5_1.get("pricing", {}).get("cache_creation_multiplier"), 1.25)
        self.assertEqual(fable_5_1.get("metadata", {}).get("context_length"), 1_000_000)
        self.assertEqual(fable_5_1.get("metadata", {}).get("max_completion_tokens"), 128_000)

        opus_5 = public_models["claude-opus-5"]
        self.assertEqual(opus_5.get("provider_model"), "claude-opus-5")
        self.assertEqual(opus_5.get("upstream_model"), "claude-opus-5")
        self.assertEqual(opus_5.get("price_input_per_million"), CLAUDE_OPUS_INPUT_PRICE_PLACEHOLDER)
        self.assertEqual(opus_5.get("price_output_per_million"), CLAUDE_OPUS_OUTPUT_PRICE_PLACEHOLDER)
        self.assertEqual(opus_5.get("billable_sku"), "claude-code-compat-text")
        self.assertEqual((opus_5.get("pricing") or {}).get("cache_creation_multiplier"), 1.25)

        opus_5_5 = public_models["claude-opus-5-5"]
        self.assertEqual(opus_5_5.get("provider_model"), "claude-opus-5-5")
        self.assertEqual(opus_5_5.get("upstream_model"), "claude-opus-5-5")
        self.assertEqual(opus_5_5.get("routing_mode"), "route_only")
        self.assertEqual(opus_5_5.get("delivery_lane"), "route_only")
        self.assertEqual(opus_5_5.get("capabilities"), ["chat/completions"])
        self.assertNotIn("upstream_url", opus_5_5)
        self.assertNotIn("api_key", opus_5_5)
        self.assertEqual(opus_5_5.get("auth_style"), "x-api-key")
        self.assertEqual(opus_5_5.get("price_input_per_million"), CLAUDE_OPUS_55_INPUT_PRICE_PLACEHOLDER)
        self.assertEqual(opus_5_5.get("price_output_per_million"), CLAUDE_OPUS_55_OUTPUT_PRICE_PLACEHOLDER)
        self.assertEqual(opus_5_5.get("billable_sku"), "claude-opus-5-5-text")
        self.assertEqual((opus_5_5.get("pricing") or {}).get("cache_read_multiplier"), 0.05)
        self.assertEqual((opus_5_5.get("pricing") or {}).get("cache_creation_multiplier"), 1.25)
        self.assertEqual((opus_5_5.get("metadata") or {}).get("provider_protocol"), "anthropic_messages")
        self.assertEqual((opus_5_5.get("metadata") or {}).get("context_length"), 1_000_000)
        self.assertEqual((opus_5_5.get("metadata") or {}).get("max_completion_tokens"), 128_000)

        for removed_alias in ("opus", "sonnet", "haiku"):
            self.assertNotIn(removed_alias, public_models)

        for alias in CLAUDE_OPUS_ALIASES:
            with self.subTest(alias=alias):
                model = public_models[alias]
                self.assertEqual(model.get("provider_model"), "${COINCOIN_FIXED_MODEL}")
                self.assertEqual(model.get("upstream_model"), "${COINCOIN_FIXED_MODEL}")
                self.assertEqual(model.get("price_input_per_million"), CLAUDE_OPUS_INPUT_PRICE_PLACEHOLDER)
                self.assertEqual(model.get("price_output_per_million"), CLAUDE_OPUS_OUTPUT_PRICE_PLACEHOLDER)

        for alias in CLAUDE_SONNET_ALIASES:
            with self.subTest(alias=alias):
                model = public_models[alias]
                expected = "${COINCOIN_CHEAP_MODEL:-${COINCOIN_FIXED_MODEL}}"
                self.assertEqual(model.get("provider_model"), expected)
                self.assertEqual(model.get("upstream_model"), expected)
                self.assertEqual(model.get("price_input_per_million"), CLAUDE_SONNET_INPUT_PRICE_PLACEHOLDER)
                self.assertEqual(model.get("price_output_per_million"), CLAUDE_SONNET_OUTPUT_PRICE_PLACEHOLDER)

        for alias in CLAUDE_HAIKU_ALIASES:
            with self.subTest(alias=alias):
                model = public_models[alias]
                expected = "${COINCOIN_CHEAP_MODEL:-${COINCOIN_FIXED_MODEL}}"
                self.assertEqual(model.get("provider_model"), expected)
                self.assertEqual(model.get("upstream_model"), expected)
                self.assertEqual(model.get("price_input_per_million"), CLAUDE_HAIKU_INPUT_PRICE_PLACEHOLDER)
                self.assertEqual(model.get("price_output_per_million"), CLAUDE_HAIKU_OUTPUT_PRICE_PLACEHOLDER)

    def test_legacy_codex_models_are_removed(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        retired = {"gpt-5.2-codex", "gpt-5.3-codex", "gpt-5.3-codex-spark"}
        self.assertTrue(retired.isdisjoint(public_models))

    def test_codex_auto_review_stays_public(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }
        model = public_models["codex-auto-review"]
        self.assertEqual(model.get("provider_model"), "codex-auto-review")
        self.assertEqual(model.get("billable_sku"), "legacy-codex-auto-review-text")
        self.assertIn("responses", model.get("capabilities") or [])

    def test_text_models_match_native_cpa_gemini_shape(self) -> None:
        for model in self.cpa_gemini_models:
            capabilities = set(model.get("capabilities") or [])
            if capabilities.intersection(IMAGE_CAPABILITIES):
                continue

            with self.subTest(model=model["id"]):
                self.assertEqual(model.get("provider_name"), "Google")
                self.assertEqual(model.get("upstream_model"), model.get("provider_model"))
                self.assertEqual(model.get("upstream_url"), "${COINCOIN_GEMINI_CPA_BASE_URL}/v1")
                self.assertEqual(model.get("api_key"), "${COINCOIN_GEMINI_CPA_API_KEY}")
                self.assertEqual(model.get("auth_style"), "${COINCOIN_GEMINI_CPA_AUTH_STYLE:-bearer}")
                metadata = model.get("metadata") or {}
                self.assertEqual(metadata.get("provider_platform"), "cpa_gemini")
                self.assertEqual(metadata.get("channel_id"), "gemini-cpa-primary")

    def test_image_models_match_native_cpa_gemini_shape(self) -> None:
        for model in self.cpa_gemini_models:
            capabilities = set(model.get("capabilities") or [])
            if not capabilities.intersection(IMAGE_CAPABILITIES):
                continue

            with self.subTest(model=model["id"]):
                self.assertEqual(model.get("provider_name"), "Google")
                self.assertEqual(model.get("upstream_model"), model.get("provider_model"))
                self.assertEqual(model.get("upstream_url"), "${COINCOIN_GEMINI_CPA_BASE_URL}/v1")
                self.assertEqual(model.get("api_key"), "${COINCOIN_GEMINI_CPA_API_KEY}")
                self.assertEqual(model.get("auth_style"), "${COINCOIN_GEMINI_CPA_AUTH_STYLE:-bearer}")
                metadata = model.get("metadata") or {}
                self.assertEqual(metadata.get("provider_platform"), "cpa_gemini")
                self.assertEqual(metadata.get("channel_id"), "gemini-cpa-primary")

    def test_upstream_direct_models_use_azure_openai_shape(self) -> None:
        for model in self.upstream_direct_models:
            capabilities = set(model.get("capabilities") or [])
            with self.subTest(model=model["id"]):
                if capabilities.intersection(EMBEDDING_CAPABILITIES):
                    self.assertEqual(capabilities, EMBEDDING_CAPABILITIES)
                    self.assertEqual(model.get("provider_name"), "OpenAI")
                    self.assertEqual(model.get("upstream_model"), model.get("provider_model"))
                    self.assertEqual(
                        model.get("upstream_url"),
                        "${COINCOIN_EMBEDDING_UPSTREAM_URL:-${COINCOIN_FALLBACK_UPSTREAM_URL:-${COINCOIN_UPSTREAM_BASE_URL}}}",
                    )
                    self.assertEqual(
                        model.get("api_key"),
                        "${COINCOIN_EMBEDDING_API_KEY:-${COINCOIN_FALLBACK_API_KEY:-${COINCOIN_UPSTREAM_API_KEY}}}",
                    )
                    continue

                if capabilities.intersection(IMAGE_CAPABILITIES):
                    self.assertEqual(model.get("provider_name"), "OpenAI")
                    self.assertEqual(model.get("upstream_model"), model.get("provider_model"))
                    if model.get("id") == "gpt-image-2.5":
                        self.assertEqual(
                            model.get("upstream_url"),
                            "${COINCOIN_IMAGE_25_UPSTREAM_URL:-${COINCOIN_IMAGE_UPSTREAM_URL:-${COINCOIN_FALLBACK_UPSTREAM_URL:-${COINCOIN_UPSTREAM_BASE_URL}}}}",
                        )
                        self.assertEqual(
                            model.get("api_key"),
                            "${COINCOIN_IMAGE_25_API_KEY:-${COINCOIN_IMAGE_API_KEY:-${COINCOIN_FALLBACK_API_KEY:-${COINCOIN_UPSTREAM_API_KEY}}}}",
                        )
                        continue
                    self.assertEqual(
                        model.get("upstream_url"),
                        "${COINCOIN_IMAGE_UPSTREAM_URL:-${COINCOIN_FALLBACK_UPSTREAM_URL:-${COINCOIN_UPSTREAM_BASE_URL}}}",
                    )
                    self.assertEqual(
                        model.get("api_key"),
                        "${COINCOIN_IMAGE_API_KEY:-${COINCOIN_FALLBACK_API_KEY:-${COINCOIN_UPSTREAM_API_KEY}}}",
                    )
                    continue

                if capabilities.intersection(TEXT_CAPABILITIES):
                    self.assertEqual(model.get("upstream_model"), model.get("provider_model"))
                    self.assertEqual(
                        model.get("upstream_url"),
                        "${COINCOIN_UPSTREAM_BASE_URL}",
                    )
                    self.assertEqual(
                        model.get("api_key"),
                        "${COINCOIN_UPSTREAM_API_KEY}",
                    )
                    compat_family = ((model.get("metadata") or {}).get("compat_family") if isinstance(model.get("metadata"), dict) else None)
                    expected_auth_style = "bearer" if compat_family == "claude-code" else "${COINCOIN_PRIMARY_AUTH_STYLE:-azure}"
                    self.assertEqual(model.get("auth_style"), expected_auth_style)
                    continue

                if capabilities.intersection(VIDEO_CAPABILITIES):
                    self.assertEqual(capabilities, VIDEO_CAPABILITIES)
                    self.assertEqual(model.get("provider_name"), "Seedance")
                    self.assertEqual(model.get("upstream_model"), model.get("provider_model"))
                    self.assertEqual(model.get("upstream_url"), "${COINCOIN_SEEDANCE_BASE_URL:-https://api.wgspai.cn}")
                    self.assertEqual(model.get("api_key"), "${COINCOIN_SEEDANCE_API_KEY}")
                    self.assertEqual(model.get("auth_style"), "bearer")
                    continue

                self.fail(f"unexpected upstream_direct capability set for {model['id']}: {sorted(capabilities)}")

    def test_billable_public_models_have_official_default_prices(self) -> None:
        public_models = {
            item["id"]: item
            for item in (self.catalog.get("models") or [])
            if isinstance(item, dict) and item.get("id")
        }

        for model_id, expected_prices in OFFICIAL_DEFAULT_TEXT_PRICES.items():
            with self.subTest(model=model_id):
                model = public_models[model_id]
                actual = (
                    int(_placeholder_default(model.get("price_input_per_million"))),
                    int(_placeholder_default(model.get("price_output_per_million"))),
                )
                self.assertEqual(actual, expected_prices)

        for model_id, expected_price in OFFICIAL_DEFAULT_IMAGE_PRICES.items():
            with self.subTest(model=model_id):
                model = public_models[model_id]
                actual = float(_placeholder_default(model.get("price_per_image_cents")))
                self.assertEqual(actual, expected_price)

        for model_id, expected_price in OFFICIAL_DEFAULT_VIDEO_PRICES.items():
            with self.subTest(model=model_id):
                model = public_models[model_id]
                actual = float(_placeholder_default(model.get("price_per_video_cents")))
                self.assertEqual(actual, expected_price)

        zero_default_fields = []
        for model in public_models.values():
            capabilities = set(model.get("capabilities") or [])
            for field in ("price_input_per_million", "price_output_per_million", "price_per_image_cents", "price_per_video_cents"):
                if field == "price_output_per_million" and capabilities == EMBEDDING_CAPABILITIES:
                    continue
                if field == "price_per_image_cents" and not capabilities.intersection(IMAGE_CAPABILITIES):
                    continue
                if field == "price_per_video_cents" and not capabilities.intersection(VIDEO_CAPABILITIES):
                    continue
                if field in {"price_input_per_million", "price_output_per_million"} and capabilities.intersection(IMAGE_CAPABILITIES):
                    continue
                if field in {"price_input_per_million", "price_output_per_million"} and capabilities.intersection(VIDEO_CAPABILITIES):
                    continue
                if _placeholder_default(model.get(field)) == "0":
                    zero_default_fields.append(f"{model['id']}:{field}")
        self.assertEqual(zero_default_fields, [])


if __name__ == "__main__":
    unittest.main()

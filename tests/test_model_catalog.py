import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import settings
from app.model_alias_overrides import override_rows_to_snapshot
from app.router import ModelCapabilityError, UnknownModelError, _resolve_placeholders, registry


LEGACY_PUBLIC_TEXT_MODELS = [
    "gpt-5.5",
    "gpt-6-sol",
    "gpt-6-luna",
    "codex-auto-review",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
]
LEGACY_PUBLIC_TEXT_PRICES = {
    "gpt-5.5": (500, 3000),
    "gpt-6-sol": (200, 1000),
    "gpt-6-luna": (10, 50),
    "codex-auto-review": (500, 3000),
    "gpt-5.6": (500, 3000),
    "gpt-5.6-sol": (500, 3000),
    "gpt-5.6-terra": (200, 1200),
    "gpt-5.6-luna": (20, 120),
}


def _legacy_text_model(model_id: str) -> dict:
    provider_model_aliases = {"gpt-5.6": "gpt-5.6-sol"}
    provider_model = provider_model_aliases.get(model_id, model_id)
    model = {
        "id": model_id,
        "owned_by": "openai",
        "provider_name": "OpenAI",
        "provider_model": provider_model,
        "capabilities": ["chat/completions", "responses"],
        "routing_mode": "legacy_auto",
        "delivery_lane": "legacy",
    }
    prices = LEGACY_PUBLIC_TEXT_PRICES.get(model_id)
    if prices:
        model["price_input_per_million"] = prices[0]
        model["price_output_per_million"] = prices[1]
    if model_id in {"gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-6-sol", "gpt-6-luna"}:
        model["pricing"] = {"cache_creation_multiplier": 1.25}
    return model


class ModelCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._originals = {
            "fixed_model": settings.fixed_model,
            "embedding_model": settings.embedding_model,
            "embedding_upstream_url": settings.embedding_upstream_url,
            "embedding_api_key": settings.embedding_api_key,
            "embedding_auth_style": settings.embedding_auth_style,
            "embedding_price_input": settings.embedding_price_input,
            "router_enabled": settings.router_enabled,
            "upstream_base_url": settings.upstream_base_url,
            "upstream_api_key": settings.upstream_api_key,
            "price_input_per_million": settings.price_input_per_million,
            "price_output_per_million": settings.price_output_per_million,
            "primary_auth_style": settings.primary_auth_style,
            "primary_strip_unsupported": settings.primary_strip_unsupported,
            "cheap_model": settings.cheap_model,
            "cheap_upstream_url": settings.cheap_upstream_url,
            "cheap_api_key": settings.cheap_api_key,
            "cheap_price_input": settings.cheap_price_input,
            "cheap_price_output": settings.cheap_price_output,
            "fallback_model": settings.fallback_model,
            "fallback_upstream_url": settings.fallback_upstream_url,
            "fallback_api_key": settings.fallback_api_key,
            "fallback_price_input": settings.fallback_price_input,
            "fallback_price_output": settings.fallback_price_output,
            "fallback_auth_style": settings.fallback_auth_style,
            "gateway_auth_style": settings.gateway_auth_style,
            "gemini_cpa_auth_style": settings.gemini_cpa_auth_style,
            "claude_compat_provider": settings.claude_compat_provider,
            "claude_compat_base_url": settings.claude_compat_base_url,
            "claude_compat_api_key": settings.claude_compat_api_key,
            "claude_compat_auth_style": settings.claude_compat_auth_style,
            "model_catalog_json": settings.model_catalog_json,
            "model_alias_overrides_path": settings.model_alias_overrides_path,
        }

        settings.fixed_model = "gpt-5.5"
        settings.embedding_model = "text-embedding-3-small"
        settings.embedding_upstream_url = ""
        settings.embedding_api_key = ""
        settings.embedding_auth_style = ""
        settings.embedding_price_input = 2
        settings.router_enabled = True
        settings.upstream_base_url = "https://legacy.example/v1"
        settings.upstream_api_key = "legacy-key"
        settings.price_input_per_million = 500
        settings.price_output_per_million = 3000
        settings.primary_auth_style = "azure"
        settings.primary_strip_unsupported = False
        settings.cheap_model = "gpt-4o-mini"
        settings.cheap_upstream_url = "https://legacy.example/v1"
        settings.cheap_api_key = "legacy-key"
        settings.cheap_price_input = 75
        settings.cheap_price_output = 450
        settings.fallback_model = "gpt-5.5"
        settings.fallback_upstream_url = "https://fallback.example/v1"
        settings.fallback_api_key = "fallback-key"
        settings.fallback_price_input = 500
        settings.fallback_price_output = 3000
        settings.fallback_auth_style = "azure"
        settings.gateway_auth_style = "bearer"
        settings.gemini_cpa_auth_style = "bearer"
        settings.claude_compat_provider = "upstream_direct"
        settings.claude_compat_base_url = "https://kiro-go.example"
        settings.claude_compat_api_key = "kiro-key"
        settings.claude_compat_auth_style = "bearer"
        settings.model_alias_overrides_path = ""
        settings.model_catalog_json = json.dumps(
            {
                "default_text_model": "gpt-5.5",
                "default_embedding_model": "text-embedding-3-small",
                "default_image_model": "gpt-image-2",
                "default_video_model": "seedance-v2-720p",
                "models": [
                    *[_legacy_text_model(model_id) for model_id in LEGACY_PUBLIC_TEXT_MODELS],
                    {
                        "id": "text-embedding-3-small",
                        "owned_by": "openai",
                        "provider_name": "OpenAI",
                        "provider_model": "text-embedding-3-small",
                        "capabilities": ["embeddings"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "text-embedding-3-small",
                        "upstream_url": "https://fallback.example/v1",
                        "api_key": "fallback-key",
                        "auth_style": "azure",
                        "price_input_per_million": 2,
                        "price_output_per_million": 0,
                        "billable_sku": "azure-text-embedding-3-small",
                    },
                    {
                        "id": "gpt-image-2",
                        "owned_by": "openai",
                        "provider_name": "OpenAI",
                        "provider_model": "gpt-image-2",
                        "capabilities": ["images/generations", "images/edits"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "gpt-image-2",
                        "upstream_url": "https://fallback.example/v1",
                        "api_key": "fallback-key",
                        "auth_style": "azure",
                        "price_per_image_cents": 5.3,
                        "billable_sku": "openai-image",
                    },
                    {
                        "id": "claude-opus-4-8",
                        "owned_by": "coincoin",
                        "provider_name": "",
                        "provider_model": "${COINCOIN_FIXED_MODEL}",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "${COINCOIN_FIXED_MODEL}",
                        "upstream_url": "https://legacy-claude.example/v1",
                        "api_key": "legacy-claude-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 500,
                        "price_output_per_million": 2500,
                        "billable_sku": "claude-code-compat-text",
                        "metadata": {"compat_family": "claude-code"},
                    },
                    {
                        "id": "claude-opus-4-7",
                        "owned_by": "coincoin",
                        "provider_name": "",
                        "provider_model": "claude-opus-4.7",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "claude-opus-4.7",
                        "upstream_url": "https://legacy-claude.example/v1",
                        "api_key": "legacy-claude-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 500,
                        "price_output_per_million": 2500,
                        "billable_sku": "claude-code-compat-text",
                        "metadata": {"compat_family": "claude-code"},
                    },
                    {
                        "id": "gemini-fast",
                        "owned_by": "google",
                        "provider_name": "Google",
                        "provider_model": "gemini-2.5-flash",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "cpa_gemini",
                        "upstream_model": "gemini-2.5-flash",
                        "upstream_url": "https://gemini-cpa.example/v1",
                        "api_key": "gemini-cpa-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 10,
                        "price_output_per_million": 40,
                        "billable_sku": "gemini-fast-text",
                        "metadata": {"provider_platform": "cpa_gemini"},
                    },
                    {
                        "id": "gemini-image",
                        "owned_by": "google",
                        "provider_name": "Google",
                        "provider_model": "gemini-3.1-flash-image",
                        "capabilities": ["images/generations", "images/edits"],
                        "routing_mode": "direct",
                        "delivery_lane": "cpa_gemini",
                        "upstream_model": "gemini-3.1-flash-image",
                        "upstream_url": "https://gemini-cpa.example/v1",
                        "api_key": "gemini-cpa-key",
                        "auth_style": "bearer",
                        "price_per_image_cents": 7,
                        "billable_sku": "gemini-image",
                        "metadata": {"provider_platform": "cpa_gemini"},
                    },
                    {
                        "id": "seedance-v2-720p",
                        "owned_by": "bytedance",
                        "provider_name": "Seedance",
                        "provider_model": "seedance-v2-720p",
                        "capabilities": ["videos/generations"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "seedance-v2-720p",
                        "upstream_url": "https://api.wgspai.cn",
                        "api_key": "seedance-key",
                        "auth_style": "bearer",
                        "price_per_video_cents": 98,
                        "billable_sku": "seedance-v2-720p-video-task",
                    },
                ],
            }
        )
        registry._initialized = False
        registry.init_from_settings()

    def tearDown(self) -> None:
        for key, value in self._originals.items():
            setattr(settings, key, value)
        registry.clear_runtime_alias_overrides()
        registry.clear_runtime_pricing_overrides()
        registry._initialized = False

    def test_default_text_model_keeps_legacy_public_alias(self) -> None:
        resolved = registry.resolve_public_model(
            None,
            "chat/completions",
            messages=[{"role": "user", "content": "hello"}],
            tools=None,
        )

        self.assertEqual(resolved.public_model.public_id, "gpt-5.5")
        self.assertEqual(resolved.backend.model_id, "gpt-4o-mini")
        self.assertEqual(resolved.backend.auth_style, "azure")
        self.assertEqual(resolved.execution_profile, "legacy_general")
        self.assertEqual(resolved.execution_pool, "cpa_general_pool")

    def test_explicit_gemini_text_model_uses_native_cpa_route(self) -> None:
        resolved = registry.resolve_public_model("gemini-fast", "responses")

        self.assertEqual(resolved.public_model.public_id, "gemini-fast")
        self.assertEqual(resolved.public_model.provider_name, "Google")
        self.assertEqual(resolved.public_model.delivery_lane, "cpa_gemini")
        self.assertEqual(resolved.backend.model_id, "gemini-2.5-flash")
        self.assertEqual(resolved.backend.upstream_url, "https://gemini-cpa.example/v1")
        self.assertEqual(resolved.backend.auth_style, "bearer")
        self.assertEqual(resolved.execution_profile, "cpa_gemini_direct")
        self.assertEqual(resolved.execution_pool, "cpa_gemini_direct_pool")
        self.assertEqual(resolved.route_reason, "catalog:gemini-fast:cpa_gemini")

    def test_public_model_pricing_multiplier_compiles_effective_prices(self) -> None:
        settings.model_catalog_json = json.dumps(
            {
                "default_text_model": "priced-fast",
                "default_video_model": "priced-video",
                "models": [
                    {
                        "id": "priced-fast",
                        "owned_by": "coincoin",
                        "provider_model": "gemini-2.5-flash",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "cpa_gemini",
                        "upstream_model": "gemini-2.5-flash",
                        "upstream_url": "https://gemini-cpa.example/v1",
                        "api_key": "gemini-cpa-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 100,
                        "price_output_per_million": 200,
                        "pricing": {
                            "model_multiplier": 1.5,
                            "output_multiplier": 2,
                            "cache_read_multiplier": 0.2,
                            "price_version": 7,
                        },
                    },
                    {
                        "id": "priced-video",
                        "owned_by": "bytedance",
                        "provider_model": "seedance-v2-720p",
                        "capabilities": ["videos/generations"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "seedance-v2-720p",
                        "upstream_url": "https://api.wgspai.cn",
                        "api_key": "seedance-key",
                        "auth_style": "bearer",
                        "price_per_video_cents": 98,
                        "pricing": {
                            "video_multiplier": 1.25,
                            "price_version": 8,
                        },
                    }
                ],
            }
        )
        registry._initialized = False
        registry.init_from_settings()

        public_model = registry.get_public_model("priced-fast")

        self.assertEqual(public_model.base_price_input_per_million, 100)
        self.assertEqual(public_model.base_price_output_per_million, 200)
        self.assertEqual(public_model.price_input_per_million, 150)
        self.assertEqual(public_model.price_output_per_million, 600)
        self.assertEqual(public_model.model_multiplier, 1.5)
        self.assertEqual(public_model.output_multiplier, 2)
        self.assertEqual(public_model.cache_read_multiplier, 0.2)
        self.assertEqual(public_model.price_version, 7)

        video_model = registry.get_public_model("priced-video")

        self.assertEqual(video_model.base_price_per_video_cents, 98)
        self.assertEqual(video_model.price_per_video_cents, 122.5)
        self.assertEqual(video_model.video_multiplier, 1.25)
        self.assertEqual(video_model.price_version, 8)

    def test_runtime_pricing_override_changes_effective_prices_without_alias_route(self) -> None:
        registry.set_runtime_pricing_overrides(
            {
                "gemini-fast": {
                    "model_multiplier": 2,
                    "output_multiplier": 1.5,
                    "cache_read_multiplier": 0.25,
                    "price_version": 3,
                }
            },
            version=3,
        )
        registry._initialized = False

        resolved = registry.resolve_public_model("gemini-fast", "responses")

        self.assertEqual(resolved.public_model.price_input_per_million, 20)
        self.assertEqual(resolved.public_model.price_output_per_million, 120)
        self.assertEqual(resolved.public_model.model_multiplier, 2)
        self.assertEqual(resolved.public_model.output_multiplier, 1.5)
        self.assertEqual(resolved.public_model.cache_read_multiplier, 0.25)
        self.assertEqual(resolved.public_model.price_version, 3)
        self.assertEqual(resolved.public_model.provider_model, "gemini-2.5-flash")

    def test_runtime_alias_override_changes_upstream_without_editing_catalog(self) -> None:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as override_file:
            json.dump(
                {
                    "aliases": {
                        "gemini-fast": {
                            "provider_model": "gemini-2.5-pro",
                            "upstream_model": "vertex-gemini-2.5-pro",
                        }
                    }
                },
                override_file,
            )
            override_file.flush()
            override_path = override_file.name

        try:
            settings.model_alias_overrides_path = override_path
            registry._initialized = False
            registry.init_from_settings()

            resolved = registry.resolve_public_model("gemini-fast", "responses")
        finally:
            os.unlink(override_path)

        self.assertEqual(resolved.public_model.public_id, "gemini-fast")
        self.assertEqual(resolved.public_model.provider_model, "gemini-2.5-pro")
        self.assertEqual(resolved.backend.model_id, "vertex-gemini-2.5-pro")

    def test_claude_compat_alias_switches_to_kiro_go_lane(self) -> None:
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()

        resolved = registry.resolve_public_model("claude-opus-4-8", "responses")

        self.assertEqual(resolved.public_model.delivery_lane, "kiro_go")
        self.assertEqual(resolved.backend.model_id, "gpt-5.5")
        self.assertEqual(resolved.backend.upstream_url, "https://kiro-go.example")
        self.assertEqual(resolved.backend.api_key, "kiro-key")
        self.assertEqual(resolved.backend.auth_style, "bearer")
        self.assertEqual(resolved.route_reason, "catalog:claude-opus-4-8:kiro_go")

    def test_explicit_kiro_public_model_aliases_resolve_when_enabled(self) -> None:
        settings.model_catalog_json = json.dumps(
            {
                "default_text_model": "claude-opus-4.7",
                "models": [
                    {
                        "id": "claude-opus-4.7",
                        "owned_by": "coincoin",
                        "provider_name": "",
                        "provider_model": "claude-opus-4.7",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "claude-opus-4.7",
                        "upstream_url": "https://legacy-claude.example/v1",
                        "api_key": "legacy-claude-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 500,
                        "price_output_per_million": 2500,
                        "billable_sku": "claude-code-compat-text",
                        "metadata": {"compat_family": "claude-code"},
                    },
                    {
                        "id": "claude-sonnet-4.5",
                        "owned_by": "coincoin",
                        "provider_name": "",
                        "provider_model": "claude-sonnet-4.5",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "claude-sonnet-4.5",
                        "upstream_url": "https://legacy-claude.example/v1",
                        "api_key": "legacy-claude-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 300,
                        "price_output_per_million": 1500,
                        "billable_sku": "claude-code-compat-text",
                        "metadata": {"compat_family": "claude-code"},
                    },
                    {
                        "id": "claude-haiku-4.5",
                        "owned_by": "coincoin",
                        "provider_name": "",
                        "provider_model": "claude-haiku-4.5",
                        "capabilities": ["chat/completions", "responses"],
                        "routing_mode": "direct",
                        "delivery_lane": "upstream_direct",
                        "upstream_model": "claude-haiku-4.5",
                        "upstream_url": "https://legacy-claude.example/v1",
                        "api_key": "legacy-claude-key",
                        "auth_style": "bearer",
                        "price_input_per_million": 100,
                        "price_output_per_million": 500,
                        "billable_sku": "claude-code-compat-text",
                        "metadata": {"compat_family": "claude-code"},
                    },
                ],
            }
        )
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()

        opus = registry.resolve_public_model("claude-opus-4.7", "responses")
        sonnet = registry.resolve_public_model("claude-sonnet-4.5", "responses")
        haiku = registry.resolve_public_model("claude-haiku-4.5", "responses")

        self.assertEqual(opus.public_model.delivery_lane, "kiro_go")
        self.assertEqual(opus.backend.model_id, "claude-opus-4.7")
        self.assertEqual(sonnet.backend.model_id, "claude-sonnet-4.5")
        self.assertEqual(haiku.backend.model_id, "claude-haiku-4.5")

    def test_runtime_alias_override_snapshot_is_used_from_memory(self) -> None:
        settings.model_alias_overrides_path = "/tmp/coincoin-override-file-should-not-be-read.json"
        registry.set_runtime_alias_overrides(
            {
                "gemini-fast": {
                    "provider_model": "gemini-2.5-pro",
                    "upstream_model": "vertex-gemini-2.5-pro",
                }
            },
            version=42,
        )
        registry._initialized = False

        with patch("app.router._load_json_file", side_effect=AssertionError("hot path should not read override file")):
            registry.init_from_settings()
            resolved = registry.resolve_public_model("gemini-fast", "responses")

        self.assertEqual(resolved.public_model.provider_model, "gemini-2.5-pro")
        self.assertEqual(resolved.backend.model_id, "vertex-gemini-2.5-pro")

    def test_db_alias_override_enabled_only_preserves_catalog_models(self) -> None:
        overrides, version = override_rows_to_snapshot(
            [
                type(
                    "Row",
                    (),
                    {
                        "alias_id": "gemini-fast",
                        "provider_model": "",
                        "upstream_model": "",
                        "enabled": 1,
                        "updated_at": None,
                    },
                )()
            ]
        )
        registry.set_runtime_alias_overrides(overrides, version=version)
        registry._initialized = False
        registry.init_from_settings()

        resolved = registry.resolve_public_model("gemini-fast", "responses")

        self.assertEqual(resolved.public_model.provider_model, "gemini-2.5-flash")
        self.assertEqual(resolved.backend.model_id, "gemini-2.5-flash")

    def test_retired_gpt_aliases_are_rejected(self) -> None:
        for model_id in (
            "gpt-5", "gpt-5.1", "gpt-5.1-codex", "gpt-5.1-codex-mini", "gpt-5.1-codex-max",
            "gpt-5.2", "gpt-5.2-codex", "gpt-5.3-codex", "gpt-5.3-codex-spark",
            "gpt-5.4", "gpt-5.4-mini", "gpt-5-codex", "gpt-5-codex-mini",
        ):
            with self.subTest(model=model_id), self.assertRaises(UnknownModelError):
                registry.resolve_public_model(model_id, "responses")

    def test_codex_auto_review_alias_stays_available(self) -> None:
        resolved = registry.resolve_public_model("codex-auto-review", "responses")

        self.assertEqual(resolved.public_model.public_id, "codex-auto-review")
        self.assertEqual(resolved.public_model.provider_model, "codex-auto-review")
        self.assertEqual(resolved.backend.model_id, "codex-auto-review")

    def test_empty_catalog_does_not_resurrect_retired_fixed_model(self) -> None:
        settings.fixed_model = "gpt-5.4"
        settings.model_catalog_json = json.dumps({"models": []})
        registry._initialized = False
        registry.init_from_settings()

        self.assertNotIn("gpt-5.4", registry.list_model_ids())
        self.assertIn("gpt-5.6-sol", registry.list_model_ids())
        self.assertEqual(registry.models["premium"].model_id, "gpt-5.6-sol")
        with self.assertRaises(UnknownModelError):
            registry.resolve_public_model("gpt-5.4", "responses")

    def test_fixed_model_gpt_5_6_maps_to_sol_provider_model(self) -> None:
        settings.fixed_model = "gpt-5.6"
        registry._initialized = False
        registry.init_from_settings()

        resolved = registry.resolve_public_model(
            "gpt-5.6",
            "chat/completions",
            messages=[{"role": "user", "content": "hello"}],
            tools=None,
        )

        self.assertEqual(resolved.public_model.public_id, "gpt-5.6")
        self.assertEqual(resolved.public_model.provider_model, "gpt-5.6-sol")
        self.assertEqual(resolved.backend.model_id, "gpt-5.6-sol")

    def test_gpt_5_6_uses_official_cache_creation_multiplier(self) -> None:
        resolved = registry.resolve_public_model(
            "gpt-5.6-terra",
            "responses",
            messages=[{"role": "user", "content": "hello"}],
            tools=None,
        )

        self.assertEqual(resolved.public_model.price_input_per_million, 200)
        self.assertEqual(resolved.public_model.cache_creation_multiplier, 1.25)
        self.assertEqual(resolved.public_model.effective_cache_creation_input_per_million, 250.0)

    def test_image_variants_require_routes_and_preserve_image_billing(self) -> None:
        from app.channel_router import ChannelRouter
        from app.usage_buffer import calculate_image_cost_cents

        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        # An unavailable variant must not silently use the legacy image backend.
        with patch("app.router.channel_router", ChannelRouter()):
            for model_id in (
                "gpt-image-2.5-flare",
                "gpt-image-2.5-sunburst",
                "gpt-image-2.6",
                "gpt-image-2.6-flare",
                "gpt-image-2.6-sunburst",
                "gpt-image-medium",
            ):
                with self.subTest(model=model_id):
                    model = registry.get_public_model(model_id)
                    self.assertIsNotNone(model)
                    self.assertEqual(model.provider_model, model_id)
                    self.assertEqual(model.price_per_image_cents, 79.5)
                    self.assertEqual(calculate_image_cost_cents(2, model.price_per_image_cents), 159)
                    for endpoint in ("images/generations", "images/edits"):
                        with self.assertRaises(ModelCapabilityError):
                            registry.resolve_public_model(model_id, endpoint)

    def test_checked_in_gpt_6_sol_and_luna_use_exact_models_and_retail_pricing(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        for model_id, expected_prices in {
            "gpt-6-sol": (200, 1000),
            "gpt-6-luna": (50, 250),
        }.items():
            with self.subTest(model=model_id):
                resolved = registry.resolve_public_model(model_id, "responses")
                model = resolved.public_model

                self.assertEqual(model.public_id, model_id)
                self.assertEqual(model.provider_model, model_id)
                self.assertEqual(resolved.backend.model_id, model_id)
                self.assertEqual(model.routing_mode, "legacy_auto")
                self.assertEqual(model.delivery_lane, "legacy")
                self.assertEqual(
                    (model.price_input_per_million, model.price_output_per_million),
                    expected_prices,
                )
                self.assertEqual(model.cache_creation_multiplier, 1.25)
                self.assertEqual(model.metadata["context_length"], 1_050_000)
                self.assertEqual(model.metadata["max_completion_tokens"], 128_000)
                self.assertEqual(model.metadata["thinking"]["default"], "medium")
                self.assertEqual(
                    model.metadata["thinking"]["levels"],
                    ["none", "low", "medium", "high", "xhigh", "max"],
                )

    def test_checked_in_luna_prices_and_billing_are_five_times_official(self) -> None:
        from app.admin import _pricing_payload
        from app.openai_compat import _serialize_public_model
        from app.usage_buffer import calculate_token_cost

        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        for model_id, base_input, base_output in (
            ("gpt-5.6-luna", 20, 120),
            ("gpt-6-luna", 10, 50),
        ):
            with self.subTest(model=model_id):
                model = registry.get_public_model(model_id)
                self.assertEqual(model.base_price_input_per_million, base_input)
                self.assertEqual(model.base_price_output_per_million, base_output)
                self.assertEqual(model.model_multiplier, 5)
                self.assertEqual(model.output_multiplier, 1)
                public = _serialize_public_model(model)
                admin = _pricing_payload(model_id)
                for public_key, admin_key, expected in (
                    ("price_input_per_million", "price_input_per_million", base_input * 5),
                    ("price_output_per_million", "price_output_per_million", base_output * 5),
                    ("price_cached_input_per_million", "effective_cached_input_per_million", base_input * 0.5),
                    ("price_cache_creation_input_per_million", "effective_cache_creation_input_per_million", base_input * 6.25),
                ):
                    self.assertEqual(public[f"coincoin_{public_key}"], expected)
                    self.assertEqual(admin[admin_key], expected)

                for input_tokens in (272_000, 272_001):
                    with self.subTest(input_tokens=input_tokens):
                        cost, prices = calculate_token_cost(
                            input_tokens, 10_000, cached_tokens=100_000, cache_creation_tokens=50_000,
                            price_input_per_million=model.price_input_per_million,
                            price_output_per_million=model.price_output_per_million,
                            cached_price_input_per_million=model.effective_cached_input_per_million,
                            cache_creation_price_input_per_million=model.effective_cache_creation_input_per_million,
                            context_pricing_tiers=model.context_pricing_tiers,
                        )
                        is_long = input_tokens > 272_000
                        input_factor, output_factor = (2, 1.5) if is_long else (1, 1)
                        official_cost = (
                            ((input_tokens - 150_000) * base_input
                             + 100_000 * base_input * 0.1
                             + 50_000 * base_input * 1.25) * input_factor
                            + 10_000 * base_output * output_factor
                        ) / 1_000_000
                        self.assertAlmostEqual(cost, official_cost * 5)
                        self.assertEqual(prices["tier"], "long_context" if is_long else "standard")

    def test_checked_in_gpt_6_1_sol_uses_exact_model_and_official_cache_prices(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        for endpoint in ("chat/completions", "responses"):
            with self.subTest(endpoint=endpoint):
                resolved = registry.resolve_public_model(
                    "gpt-6.1-sol", endpoint,
                    messages=[{"role": "user", "content": "hello"}],
                    tools=[{"type": "function", "function": {"name": "read_file"}}],
                )
                model = resolved.public_model
                self.assertEqual(model.provider_model, "gpt-6.1-sol")
                self.assertEqual(resolved.backend.model_id, "gpt-6.1-sol")
                self.assertEqual(model.routing_mode, "legacy_auto")
                self.assertEqual(model.delivery_lane, "legacy")
                self.assertEqual(model.billable_sku, "legacy-gpt-6.1-sol-text")
                self.assertEqual(model.price_input_per_million, 200)
                self.assertEqual(model.price_output_per_million, 1000)
                self.assertEqual(model.model_multiplier, 1.0)
                self.assertEqual(model.cache_read_multiplier, 0.05)
                self.assertEqual(model.cache_creation_multiplier, 1.25)
                self.assertEqual(model.effective_cached_input_per_million, 10.0)
                self.assertEqual(model.effective_cache_creation_input_per_million, 250.0)
                self.assertEqual(model.metadata["context_length"], 1_050_000)
                self.assertEqual(model.metadata["max_completion_tokens"], 128_000)
                self.assertEqual(model.metadata["thinking"]["default"], "medium")
                self.assertEqual(model.metadata["thinking"]["levels"], ["low", "medium", "high", "xhigh", "max"])

    def test_checked_in_gpt_6_1_terra_uses_exact_model_and_official_prices(self) -> None:
        from app.usage_buffer import calculate_token_cost

        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        for endpoint in ("chat/completions", "responses"):
            with self.subTest(endpoint=endpoint):
                resolved = registry.resolve_public_model(
                    "gpt-6.1-terra", endpoint,
                    messages=[{"role": "user", "content": "hello"}],
                    tools=[{"type": "function", "function": {"name": "read_file"}}],
                )
                model = resolved.public_model
                self.assertEqual(model.provider_model, "gpt-6.1-terra")
                self.assertEqual(resolved.backend.model_id, "gpt-6.1-terra")
                self.assertEqual(model.routing_mode, "legacy_auto")
                self.assertEqual(model.delivery_lane, "legacy")
                self.assertEqual(model.billable_sku, "legacy-gpt-6.1-terra-text")
                self.assertEqual(model.price_input_per_million, 100)
                self.assertEqual(model.price_output_per_million, 500)
                self.assertEqual(model.model_multiplier, 1.0)
                self.assertEqual(model.cache_read_multiplier, 0.05)
                self.assertEqual(model.cache_creation_multiplier, 1.25)
                self.assertEqual(model.effective_cached_input_per_million, 5.0)
                self.assertEqual(model.effective_cache_creation_input_per_million, 125.0)
                self.assertEqual(model.metadata["context_length"], 1_050_000)
                self.assertEqual(model.metadata["max_completion_tokens"], 128_000)
                self.assertEqual(model.metadata["thinking"]["default"], "medium")
                self.assertEqual(
                    model.metadata["thinking"]["levels"],
                    ["none", "low", "medium", "high", "xhigh", "max"],
                )

        model = registry.get_public_model("gpt-6.1-terra")
        for input_tokens in (272_000, 272_001):
            with self.subTest(input_tokens=input_tokens):
                cost, prices = calculate_token_cost(
                    input_tokens, 10_000, cached_tokens=100_000, cache_creation_tokens=50_000,
                    price_input_per_million=model.price_input_per_million,
                    price_output_per_million=model.price_output_per_million,
                    cached_price_input_per_million=model.effective_cached_input_per_million,
                    cache_creation_price_input_per_million=model.effective_cache_creation_input_per_million,
                    context_pricing_tiers=model.context_pricing_tiers,
                )
                is_long = input_tokens > 272_000
                input_factor, output_factor = (2, 1.5) if is_long else (1, 1)
                # Official Standard: $1 input, $0.05 cached, $1.25 cache write, $5 output.
                official_cost = (
                    ((input_tokens - 150_000) * 100 + 100_000 * 5 + 50_000 * 125) * input_factor
                    + 10_000 * 500 * output_factor
                ) / 1_000_000
                self.assertAlmostEqual(cost, official_cost)
                self.assertEqual(prices["tier"], "long_context" if is_long else "standard")

    def test_checked_in_gpt_6_2_and_6_3_models_use_exact_models_and_official_prices(self) -> None:
        from app.usage_buffer import calculate_token_cost

        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        # Official Standard per million tokens: input, output, cached input, 30-minute cache write.
        expected = {
            "gpt-6.2-astra": (800, 4000, 40.0, 1000.0),
            "gpt-6.2-sol": (200, 1000, 10.0, 250.0),
            "gpt-6.3-astra": (800, 4000, 40.0, 1000.0),
        }
        for model_id, (input_price, output_price, cached_price, write_price) in expected.items():
            for endpoint in ("chat/completions", "responses"):
                with self.subTest(model=model_id, endpoint=endpoint):
                    resolved = registry.resolve_public_model(
                        model_id, endpoint,
                        messages=[{"role": "user", "content": "hello"}],
                        tools=[{"type": "function", "function": {"name": "read_file"}}],
                    )
                    model = resolved.public_model
                    self.assertEqual(model.provider_model, model_id)
                    self.assertEqual(resolved.backend.model_id, model_id)
                    self.assertEqual(model.routing_mode, "legacy_auto")
                    self.assertEqual(model.delivery_lane, "legacy")
                    self.assertEqual(model.billable_sku, f"legacy-{model_id}-text")
                    self.assertEqual(model.price_input_per_million, input_price)
                    self.assertEqual(model.price_output_per_million, output_price)
                    self.assertEqual(model.model_multiplier, 1.0)
                    self.assertEqual(model.cache_read_multiplier, 0.05)
                    self.assertEqual(model.cache_creation_multiplier, 1.25)
                    self.assertEqual(model.effective_cached_input_per_million, cached_price)
                    self.assertEqual(model.effective_cache_creation_input_per_million, write_price)
                    self.assertEqual(model.metadata["context_length"], 1_050_000)
                    self.assertEqual(model.metadata["max_completion_tokens"], 128_000)
                    self.assertEqual(model.metadata["thinking"]["default"], "medium")
                    self.assertEqual(
                        model.metadata["thinking"]["levels"],
                        ["low", "medium", "high", "xhigh", "max"],
                    )

            model = registry.get_public_model(model_id)
            for input_tokens in (272_000, 272_001):
                with self.subTest(model=model_id, input_tokens=input_tokens):
                    cost, prices = calculate_token_cost(
                        input_tokens, 10_000, cached_tokens=100_000, cache_creation_tokens=50_000,
                        price_input_per_million=model.price_input_per_million,
                        price_output_per_million=model.price_output_per_million,
                        cached_price_input_per_million=model.effective_cached_input_per_million,
                        cache_creation_price_input_per_million=model.effective_cache_creation_input_per_million,
                        context_pricing_tiers=model.context_pricing_tiers,
                    )
                    is_long = input_tokens > 272_000
                    input_factor, output_factor = (2, 1.5) if is_long else (1, 1)
                    official_cost = (
                        ((input_tokens - 150_000) * input_price + 100_000 * cached_price + 50_000 * write_price)
                        * input_factor
                        + 10_000 * output_price * output_factor
                    ) / 1_000_000
                    self.assertAlmostEqual(cost, official_cost)
                    self.assertEqual(prices["tier"], "long_context" if is_long else "standard")

    def test_checked_in_claude_sonnet_5_5_uses_native_route_and_fourfold_pricing(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        sonnet = registry.get_public_model("claude-sonnet-5-5")

        self.assertIsNotNone(sonnet)
        self.assertEqual(sonnet.owned_by, "anthropic")
        self.assertEqual(sonnet.provider_model, "claude-sonnet-5-5")
        self.assertEqual(sonnet.upstream_model, "claude-sonnet-5-5")
        self.assertEqual(sonnet.routing_mode, "route_only")
        self.assertEqual(sonnet.delivery_lane, "route_only")
        self.assertEqual(sonnet.capabilities, ("chat/completions",))
        self.assertEqual(sonnet.auth_style, "x-api-key")
        self.assertEqual(sonnet.billable_sku, "claude-sonnet-5-5-text")
        self.assertEqual(sonnet.base_price_input_per_million, 200)
        self.assertEqual(sonnet.base_price_output_per_million, 1000)
        self.assertEqual(sonnet.model_multiplier, 4.0)
        self.assertEqual(sonnet.output_multiplier, 1.0)
        self.assertEqual(sonnet.price_input_per_million, 800)
        self.assertEqual(sonnet.price_output_per_million, 4000)
        self.assertEqual(sonnet.cache_read_multiplier, 0.1)
        self.assertEqual(sonnet.cache_creation_multiplier, 1.25)
        self.assertEqual(sonnet.effective_cached_input_per_million, 80.0)
        self.assertEqual(sonnet.effective_cache_creation_input_per_million, 1000.0)
        self.assertEqual(sonnet.metadata["provider_protocol"], "anthropic_messages")
        self.assertEqual(sonnet.metadata["context_length"], 1_000_000)
        self.assertEqual(sonnet.metadata["max_completion_tokens"], 128_000)
        self.assertEqual(sonnet.metadata["thinking"], {"type": "adaptive", "default_effort": "high"})

        for endpoint in ("chat/completions", "responses"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ModelCapabilityError):
                registry.resolve_public_model("claude-sonnet-5-5", endpoint)

    def test_checked_in_claude_sonnet_5_5_runtime_pricing_keeps_cache_write_rate(self) -> None:
        settings.model_catalog_json = ""
        registry.set_runtime_pricing_overrides({
            "claude-sonnet-5-5": {
                "model_multiplier": 4.0,
                "output_multiplier": 1.0,
                "cache_read_multiplier": 0.1,
            },
        }, version=1)
        registry._initialized = False
        registry.init_from_settings()

        sonnet = registry.get_public_model("claude-sonnet-5-5")
        self.assertEqual(sonnet.price_input_per_million, 800)
        self.assertEqual(sonnet.price_output_per_million, 4000)
        self.assertEqual(sonnet.effective_cached_input_per_million, 80.0)
        self.assertEqual(sonnet.effective_cache_creation_input_per_million, 1000.0)

    def test_checked_in_claude_opus_5_5_uses_anthropic_route_and_pricing(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        opus = registry.get_public_model("claude-opus-5-5")

        self.assertIsNotNone(opus)
        self.assertEqual(opus.owned_by, "anthropic")
        self.assertEqual(opus.provider_model, "claude-opus-5-5")
        self.assertEqual(opus.upstream_model, "claude-opus-5-5")
        self.assertEqual(opus.routing_mode, "route_only")
        self.assertEqual(opus.delivery_lane, "route_only")
        self.assertEqual(opus.capabilities, ("chat/completions",))
        self.assertEqual(opus.auth_style, "x-api-key")
        self.assertEqual(opus.billable_sku, "claude-opus-5-5-text")
        self.assertEqual(opus.price_input_per_million, 400)
        self.assertEqual(opus.price_output_per_million, 2000)
        self.assertEqual(opus.cache_read_multiplier, 0.05)
        self.assertEqual(opus.cache_creation_multiplier, 1.25)
        self.assertEqual(opus.effective_cached_input_per_million, 20.0)
        self.assertEqual(opus.effective_cache_creation_input_per_million, 500.0)
        self.assertEqual(opus.metadata["provider_protocol"], "anthropic_messages")
        self.assertEqual(opus.metadata["context_length"], 1_000_000)
        self.assertEqual(opus.metadata["max_completion_tokens"], 128_000)
        self.assertEqual(opus.metadata["thinking"]["type"], "adaptive")

        with self.assertRaises(ModelCapabilityError):
            registry.resolve_public_model("claude-opus-5-5", "chat/completions")

    def test_checked_in_claude_opus_5_uses_official_model_and_pricing(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        opus = registry.get_public_model("claude-opus-5")

        self.assertIsNotNone(opus)
        self.assertEqual(opus.owned_by, "anthropic")
        self.assertEqual(opus.provider_model, "claude-opus-5")
        self.assertEqual(opus.upstream_model, "claude-opus-5")
        self.assertEqual(opus.routing_mode, "route_only")
        self.assertEqual(opus.delivery_lane, "route_only")
        self.assertEqual(opus.capabilities, ("chat/completions", "responses"))
        self.assertEqual(opus.billable_sku, "claude-code-compat-text")
        self.assertEqual(opus.price_input_per_million, 500)
        self.assertEqual(opus.price_output_per_million, 2500)
        self.assertEqual(opus.cache_creation_multiplier, 1.25)
        self.assertEqual(opus.effective_cache_creation_input_per_million, 625.0)
        self.assertEqual(opus.effective_cached_input_per_million, 50.0)
        self.assertEqual(opus.metadata["context_length"], 1_000_000)
        self.assertEqual(opus.metadata["max_completion_tokens"], 128_000)
        self.assertEqual(opus.metadata["thinking"]["default"], "adaptive")
        self.assertEqual(opus.metadata["thinking"]["levels"], ["low", "medium", "high", "xhigh", "max"])

        with self.assertRaises(ModelCapabilityError):
            registry.resolve_public_model("claude-opus-5", "chat/completions")

    def test_checked_in_claude_opus_5_maps_to_kiro_go_when_enabled(self) -> None:
        settings.model_catalog_json = ""
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()

        resolved = registry.resolve_public_model("claude-opus-5", "responses")

        self.assertEqual(resolved.public_model.delivery_lane, "kiro_go")
        self.assertEqual(resolved.backend.model_id, "claude-opus-5")
        self.assertEqual(resolved.backend.upstream_url, "https://kiro-go.example")
        self.assertEqual(resolved.route_reason, "catalog:claude-opus-5:kiro_go")

    def test_checked_in_claude_opus_4_6_hyphen_alias_maps_to_kiro_go_dot_model(self) -> None:
        settings.model_catalog_json = ""
        settings.claude_compat_provider = "kiro_go"
        registry._initialized = False
        registry.init_from_settings()

        resolved = registry.resolve_public_model("claude-opus-4-6", "responses")

        self.assertEqual(resolved.public_model.public_id, "claude-opus-4-6")
        self.assertEqual(resolved.public_model.delivery_lane, "kiro_go")
        self.assertEqual(resolved.backend.model_id, "claude-opus-4.6")
        self.assertEqual(resolved.backend.upstream_url, "https://kiro-go.example")
        self.assertEqual(resolved.public_model.metadata["provider_route_aliases"], ["claude-opus-4.6"])
        self.assertEqual(resolved.route_reason, "catalog:claude-opus-4-6:kiro_go")

    def test_checked_in_grok_models_have_explicit_route_only_upstreams(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        expected = {
            "grok-4.5": ("grok-4.5", "grok-4.5", "xai-grok-4.5-text"),
            "grok-4.6": ("grok-4.6", "grok-4.6", "xai-grok-4.6-text"),
            "grok-build": ("grok-4.5", "grok-4.5", "xai-grok-build-text"),
        }
        for public_id, (provider_model, upstream_model, billable_sku) in expected.items():
            model = registry.get_public_model(public_id)
            with self.subTest(model=public_id):
                self.assertIsNotNone(model)
                self.assertEqual(model.owned_by, "xai")
                self.assertEqual(model.provider_model, provider_model)
                self.assertEqual(model.upstream_model, upstream_model)
                self.assertEqual(model.routing_mode, "route_only")
                self.assertEqual(model.delivery_lane, "route_only")
                self.assertEqual(model.capabilities, ("chat/completions", "responses"))
                self.assertEqual(model.billable_sku, billable_sku)
                self.assertEqual(model.price_input_per_million, 500)
                self.assertEqual(model.price_output_per_million, 3000)
                self.assertEqual(
                    model.metadata["supported_parameters"],
                    ["stream", "reasoning_effort", "tools", "vision"],
                )

        grok_46 = registry.get_public_model("grok-4.6")
        self.assertEqual(grok_46.metadata["display_name"], "Grok 4.6")
        self.assertEqual(grok_46.metadata["version"], "grok-4.6")
        self.assertEqual(grok_46.metadata["context_length"], 500000)
        build = registry.get_public_model("grok-build")
        self.assertEqual(build.metadata["preferred_api_backend"], "responses")
        with self.assertRaises(ModelCapabilityError):
            registry.resolve_public_model("grok-build", "responses")

    def test_checked_in_kedaya_gemini_models_are_route_only_at_three_times_price(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        # base input/output cents per 1M (kedaya reference_pricing), cache-read multiplier
        expected = {
            "gemini-4-neon": (300, 1500, 0.05),
            "gemini-4-hydrogen": (150, 750, 0.05),
            "gemini-4-carbon": (200, 1000, 0.05),
            "gemini-4-argon": (400, 2000, 0.05),
            "gemini-3.8-flash": (75, 375, 0.1),
        }
        for model_id, (base_in, base_out, cache_mult) in expected.items():
            with self.subTest(model=model_id):
                model = registry.get_public_model(model_id)
                self.assertIsNotNone(model)
                self.assertEqual(model.owned_by, "google")
                self.assertEqual(model.provider_model, model_id)
                self.assertEqual(model.upstream_model, model_id)
                self.assertEqual(model.routing_mode, "route_only")
                self.assertEqual(model.delivery_lane, "route_only")
                self.assertEqual(model.capabilities, ("chat/completions", "responses"))
                self.assertEqual(model.billable_sku, f"{model_id}-text")
                self.assertEqual(model.model_multiplier, 3.0)
                self.assertEqual(model.base_price_input_per_million, base_in)
                self.assertEqual(model.base_price_output_per_million, base_out)
                self.assertEqual(model.price_input_per_million, base_in * 3)
                self.assertEqual(model.price_output_per_million, base_out * 3)
                self.assertEqual(model.cache_read_multiplier, cache_mult)
                self.assertAlmostEqual(model.effective_cached_input_per_million, base_in * 3 * cache_mult)
                self.assertEqual(model.metadata["context_length"], 1048576)

                # No silent fallback to another backend when no channel route exists.
                for endpoint in ("chat/completions", "responses"):
                    with self.assertRaises(ModelCapabilityError):
                        registry.resolve_public_model(model_id, endpoint)

    def test_checked_in_deepseek_models_are_route_only_for_newapi_channel(self) -> None:
        settings.model_catalog_json = ""
        registry._initialized = False
        registry.init_from_settings()

        expected_models = {
            "deepseek-v4-pro": {
                "input": 44,
                "output": 87,
                "cache_multiplier": 0.008333333333333333,
                "effective_cached_input": 0.3667,
            },
            "deepseek-v4-flash": {
                "input": 14,
                "output": 28,
                "cache_multiplier": 0.02,
                "effective_cached_input": 0.28,
            },
        }
        for model_id, expected in expected_models.items():
            with self.subTest(model_id=model_id):
                model = registry.get_public_model(model_id)

                self.assertIsNotNone(model)
                self.assertEqual(model.owned_by, "deepseek")
                self.assertEqual(model.provider_name, "DeepSeek")
                self.assertEqual(model.provider_model, model_id)
                self.assertEqual(model.upstream_model, model_id)
                self.assertEqual(model.routing_mode, "route_only")
                self.assertEqual(model.delivery_lane, "route_only")
                self.assertEqual(model.capabilities, ("chat/completions", "responses"))
                self.assertEqual(model.billable_sku, f"{model_id}-text")
                self.assertEqual(model.price_input_per_million, expected["input"])
                self.assertEqual(model.price_output_per_million, expected["output"])
                self.assertEqual(model.cache_read_multiplier, expected["cache_multiplier"])
                self.assertEqual(model.effective_cached_input_per_million, expected["effective_cached_input"])
                self.assertEqual(model.metadata["provider_platform"], "new_api")
                self.assertEqual(model.metadata["preferred_api_backend"], "responses")

                with self.assertRaises(ModelCapabilityError):
                    registry.resolve_public_model(model_id, "responses")

    def test_explicit_gpt_5_5_alias_keeps_legacy_lane(self) -> None:
        resolved = registry.resolve_public_model(
            "gpt-5.5",
            "responses",
            messages=[{"role": "user", "content": "hello"}],
            tools=None,
        )

        self.assertEqual(resolved.public_model.public_id, "gpt-5.5")
        self.assertEqual(resolved.backend.model_id, "gpt-5.5")
        self.assertEqual(resolved.execution_profile, "legacy_general")
        self.assertEqual(resolved.execution_pool, "cpa_general_pool")
        self.assertEqual(resolved.route_reason, "catalog:gpt-5.5:legacy_explicit")
        self.assertTrue(resolved.lock_model_selection)

    def test_catalog_lists_all_expected_legacy_gpt_aliases(self) -> None:
        text_model_ids = [
            model.public_id
            for model in registry.list_public_models("chat/completions")
            if model.routing_mode == "legacy_auto"
        ]

        self.assertEqual(text_model_ids, LEGACY_PUBLIC_TEXT_MODELS)

    def test_default_image_model_is_used_when_model_is_omitted(self) -> None:
        resolved = registry.resolve_public_model(None, "images/generations")

        self.assertEqual(resolved.public_model.public_id, "gpt-image-2")
        self.assertEqual(resolved.public_model.delivery_lane, "upstream_direct")
        self.assertEqual(resolved.backend.model_id, "gpt-image-2")
        self.assertEqual(resolved.backend.upstream_url, "https://fallback.example/v1")
        self.assertEqual(resolved.execution_profile, "upstream_direct_direct")
        self.assertEqual(resolved.execution_pool, "upstream_direct_direct_pool")
        self.assertEqual(resolved.route_reason, "catalog:gpt-image-2:upstream_direct")

    def test_default_image_model_supports_image_edits(self) -> None:
        resolved = registry.resolve_public_model(None, "images/edits")

        self.assertEqual(resolved.public_model.public_id, "gpt-image-2")
        self.assertEqual(resolved.public_model.delivery_lane, "upstream_direct")
        self.assertEqual(resolved.backend.model_id, "gpt-image-2")
        self.assertEqual(resolved.backend.upstream_url, "https://fallback.example/v1")
        self.assertEqual(resolved.execution_profile, "upstream_direct_direct")
        self.assertEqual(resolved.execution_pool, "upstream_direct_direct_pool")
        self.assertEqual(resolved.route_reason, "catalog:gpt-image-2:upstream_direct")

    def test_explicit_gemini_image_model_uses_native_cpa_route(self) -> None:
        resolved = registry.resolve_public_model("gemini-image", "images/generations")

        self.assertEqual(resolved.public_model.public_id, "gemini-image")
        self.assertEqual(resolved.public_model.delivery_lane, "cpa_gemini")
        self.assertEqual(resolved.backend.model_id, "gemini-3.1-flash-image")
        self.assertEqual(resolved.backend.upstream_url, "https://gemini-cpa.example/v1")
        self.assertEqual(resolved.execution_profile, "cpa_gemini_direct")
        self.assertEqual(resolved.execution_pool, "cpa_gemini_direct_pool")
        self.assertEqual(resolved.route_reason, "catalog:gemini-image:cpa_gemini")

    def test_string_false_enabled_flag_hides_public_gemini_models(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        for model in catalog["models"]:
            if model.get("owned_by") == "google":
                model["enabled"] = "false"
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

        public_ids = [model.public_id for model in registry.list_public_models()]
        self.assertNotIn("gemini-fast", public_ids)
        self.assertNotIn("gemini-image", public_ids)

        resolved = registry.resolve_public_model(None, "images/generations")
        self.assertEqual(resolved.public_model.public_id, "gpt-image-2")

    def test_openai_image_lane_can_become_default_when_gemini_is_disabled(self) -> None:
        catalog = json.loads(settings.model_catalog_json)
        for model in catalog["models"]:
            if model.get("owned_by") == "google":
                model["enabled"] = "false"
        settings.model_catalog_json = json.dumps(catalog)
        registry._initialized = False
        registry.init_from_settings()

        resolved = registry.resolve_public_model(None, "images/generations")

        self.assertEqual(resolved.public_model.public_id, "gpt-image-2")
        self.assertEqual(resolved.public_model.delivery_lane, "upstream_direct")
        self.assertEqual(resolved.backend.model_id, "gpt-image-2")
        self.assertEqual(resolved.backend.upstream_url, "https://fallback.example/v1")
        self.assertEqual(resolved.backend.auth_style, "azure")
        self.assertEqual(resolved.execution_profile, "upstream_direct_direct")
        self.assertEqual(resolved.execution_pool, "upstream_direct_direct_pool")
        self.assertEqual(resolved.route_reason, "catalog:gpt-image-2:upstream_direct")

    def test_default_embedding_model_uses_dedicated_azure_lane(self) -> None:
        resolved = registry.resolve_public_model(None, "embeddings")

        self.assertEqual(resolved.public_model.public_id, "text-embedding-3-small")
        self.assertEqual(resolved.public_model.delivery_lane, "upstream_direct")
        self.assertEqual(resolved.backend.model_id, "text-embedding-3-small")
        self.assertEqual(resolved.backend.upstream_url, "https://fallback.example/v1")
        self.assertEqual(resolved.backend.auth_style, "azure")
        self.assertEqual(resolved.execution_profile, "embedding_direct")
        self.assertEqual(resolved.execution_pool, "upstream_embedding_pool")
        self.assertEqual(resolved.route_reason, "catalog:text-embedding-3-small:upstream_direct")

    def test_default_video_model_uses_seedance_lane(self) -> None:
        resolved = registry.resolve_public_model(None, "videos/generations")

        self.assertEqual(resolved.public_model.public_id, "seedance-v2-720p")
        self.assertEqual(resolved.public_model.delivery_lane, "upstream_direct")
        self.assertEqual(resolved.public_model.price_per_video_cents, 98)
        self.assertEqual(resolved.backend.model_id, "seedance-v2-720p")
        self.assertEqual(resolved.backend.upstream_url, "https://api.wgspai.cn")
        self.assertEqual(resolved.backend.auth_style, "bearer")
        self.assertEqual(resolved.execution_profile, "upstream_direct_direct")
        self.assertEqual(resolved.execution_pool, "upstream_direct_direct_pool")
        self.assertEqual(resolved.route_reason, "catalog:seedance-v2-720p:upstream_direct")

    def test_explicit_embedding_model_uses_dedicated_azure_lane(self) -> None:
        resolved = registry.resolve_public_model("text-embedding-3-small", "embeddings")

        self.assertEqual(resolved.public_model.public_id, "text-embedding-3-small")
        self.assertEqual(resolved.backend.model_id, "text-embedding-3-small")
        self.assertEqual(resolved.backend.upstream_url, "https://fallback.example/v1")
        self.assertEqual(resolved.backend.auth_style, "azure")
        self.assertEqual(resolved.execution_profile, "embedding_direct")
        self.assertEqual(resolved.execution_pool, "upstream_embedding_pool")
        self.assertEqual(resolved.route_reason, "catalog:text-embedding-3-small:upstream_direct")

    def test_nested_placeholder_prefers_explicit_image_upstream_url(self) -> None:
        template = "${COINCOIN_IMAGE_UPSTREAM_URL:-${COINCOIN_FALLBACK_UPSTREAM_URL:-${COINCOIN_UPSTREAM_BASE_URL}}}"
        with patch.dict(
            os.environ,
            {
                "COINCOIN_IMAGE_UPSTREAM_URL": "https://cliproxyapi-deploy-production.up.railway.app/v1",
                "COINCOIN_FALLBACK_UPSTREAM_URL": "https://fallback.example/v1",
                "COINCOIN_UPSTREAM_BASE_URL": "https://legacy.example/v1",
            },
            clear=False,
        ):
            resolved = _resolve_placeholders(template)

        self.assertEqual(resolved, "https://cliproxyapi-deploy-production.up.railway.app/v1")

    def test_nested_placeholder_falls_back_cleanly_without_trailing_braces(self) -> None:
        template = "${COINCOIN_IMAGE_UPSTREAM_URL:-${COINCOIN_FALLBACK_UPSTREAM_URL:-${COINCOIN_UPSTREAM_BASE_URL}}}"
        with patch.dict(
            os.environ,
            {
                "COINCOIN_IMAGE_UPSTREAM_URL": "",
                "COINCOIN_FALLBACK_UPSTREAM_URL": "https://fallback.example/v1",
                "COINCOIN_UPSTREAM_BASE_URL": "https://legacy.example/v1",
            },
            clear=False,
        ):
            resolved = _resolve_placeholders(template)

        self.assertEqual(resolved, "https://fallback.example/v1")

    def test_image_model_rejects_chat_endpoint(self) -> None:
        with self.assertRaises(ModelCapabilityError):
            registry.resolve_public_model("gemini-image", "chat/completions")

    def test_video_model_rejects_chat_endpoint(self) -> None:
        with self.assertRaises(ModelCapabilityError):
            registry.resolve_public_model("seedance-v2-720p", "chat/completions")

    def test_legacy_text_model_rejects_embeddings_endpoint(self) -> None:
        with self.assertRaises(ModelCapabilityError):
            registry.resolve_public_model("gpt-5.5", "embeddings")


if __name__ == "__main__":
    unittest.main()

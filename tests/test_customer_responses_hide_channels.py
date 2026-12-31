import json
import unittest
from types import SimpleNamespace

from app import gemini_cpa
from app.media_artifacts import _serialize_artifact
from app.models import MediaArtifact
from app.openai_compat import _serialize_public_model
from app.proxy import filter_headers
from app.router import registry


class CustomerResponsesHideChannelsTests(unittest.TestCase):
    """Nothing a customer can read may tell which upstream served the request."""

    def test_only_listed_upstream_headers_reach_the_client(self) -> None:
        kept = filter_headers(
            {
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Retry-After": "3",
                "X-Accel-Buffering": "no",
                "X-Reasoning-Included": "true",
                "Content-Encoding": "gzip",
                "X-New-Api-Version": "v1.0.0+relay-name",
                "X-Oneapi-Request-Id": "20261231",
                "Anthropic-Organization-Id": "org-upstream",
                "X-Codex-Primary-Used-Percent": "41",
                "X-Some-Future-Relay-Header": "relay-name",
            }
        )
        self.assertEqual(
            kept,
            {
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Retry-After": "3",
                "X-Accel-Buffering": "no",
                "X-Reasoning-Included": "true",
            },
        )

    def test_model_list_publishes_no_upstream_details(self) -> None:
        models = [_serialize_public_model(model) for model in registry.list_public_models()]
        self.assertTrue(models)
        for model in models:
            with self.subTest(model=model["id"]):
                self.assertNotIn("coincoin_delivery_lane", model)
                metadata = model["coincoin_metadata"]
                self.assertFalse(
                    [key for key in metadata if key.startswith(("upstream_", "provider_", "channel_", "execution_"))]
                )
                self.assertNotRegex(json.dumps(metadata).lower(), r"channel|new api")

    def test_unlisted_metadata_is_hidden_and_listed_metadata_is_kept(self) -> None:
        source = next(iter(registry.list_public_models()))
        model = SimpleNamespace(**{name: getattr(source, name) for name in source.__dataclass_fields__})
        model.metadata = {"tier": "stable", "context_length": 1000, "upstream_base_url": "https://relay.example/v1", "new_key": 1}
        self.assertEqual(
            _serialize_public_model(model)["coincoin_metadata"], {"tier": "stable", "context_length": 1000}
        )

    def test_media_list_hides_the_upstream(self) -> None:
        item = MediaArtifact(
            id="ma_1",
            media_type="image",
            endpoint="images/generations",
            model="gpt-image-2",
            provider_model="relay-image-model",
            upstream_request_id="relay-request",
            route_reason="catalog:gpt-image-2:channel:ch_secret",
        )
        payload = _serialize_artifact(item)
        self.assertEqual(payload["model"], "gpt-image-2")
        self.assertNotRegex(json.dumps(payload), r"relay-|ch_secret|route_reason|provider_model|upstream")

    def test_gemini_channel_is_not_named_in_a_header(self) -> None:
        self.assertFalse(hasattr(gemini_cpa, "iter_channel_debug_headers"))


if __name__ == "__main__":
    unittest.main()

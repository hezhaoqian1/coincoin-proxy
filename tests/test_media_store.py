import unittest
import json
from datetime import datetime

from app.media_store import extract_media_urls, job_result_image, record_media_artifacts
from app.models import MediaArtifact, MediaArtifactBlob


class _FakeSession:
    def __init__(self) -> None:
        self.items = []

    def add(self, item) -> None:
        self.items.append(item)


class MediaStoreTests(unittest.TestCase):
    def test_extracts_image_urls_from_supported_response_shapes(self) -> None:
        self.assertEqual(
            extract_media_urls(
                "image",
                {
                    "data": [
                        {"url": "https://example.com/a.png"},
                        {"image_url": {"url": "https://example.com/b.png"}},
                        {"download_url": "http://example.com/c.png"},
                        {"b64_json": "not-stored"},
                        {"url": "data:image/png;base64,skip"},
                    ],
                    "result": {
                        "images": [{"url": "https://example.com/d.png"}],
                        "output": {"data": [{"url": "https://example.com/e.png"}]},
                    },
                },
            ),
            [
                "https://example.com/a.png",
                "https://example.com/b.png",
                "http://example.com/c.png",
                "https://example.com/d.png",
                "https://example.com/e.png",
            ],
        )

    def test_extracts_video_urls_from_nested_task_responses(self) -> None:
        self.assertEqual(
            extract_media_urls(
                "video",
                {
                    "code": 0,
                    "data": {
                        "status": "completed",
                        "output": {"url": "https://example.com/final.mp4"},
                    },
                },
            ),
            ["https://example.com/final.mp4"],
        )
        self.assertEqual(
            extract_media_urls(
                "video",
                {
                    "result": {
                        "data": {
                            "output": {"video_url": {"url": "https://example.com/result.mp4"}},
                        },
                    },
                },
            ),
            ["https://example.com/result.mp4"],
        )

    def test_ignores_unsupported_media_types_and_inline_data(self) -> None:
        self.assertEqual(extract_media_urls("audio", {"url": "https://example.com/a.mp3"}), [])
        self.assertEqual(extract_media_urls("image", {"data": [{"url": "data:image/png;base64,abc"}]}), [])
        self.assertEqual(extract_media_urls("video", {"output": {"url": "data:video/mp4;base64,abc"}}), [])


class MediaStoreAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def _record(self, source_type: str, payload: dict) -> tuple[int, list]:
        session = _FakeSession()
        created = await record_media_artifacts(
            session,
            user_id="u_test",
            api_key_id="k_test",
            media_type="image",
            endpoint="images/generations",
            model="gpt-image-2",
            provider_model="gpt-image-2",
            payload=payload,
            source_type=source_type,
            source_id="src_test",
            cost_cents=110,
            completed_at=datetime.utcnow(),
        )
        return created, session.items

    async def test_request_images_are_stored_in_the_database(self) -> None:
        created, items = await self._record(
            "request",
            {"data": [{"b64_json": "iVBO\nRw0KGgo="}, {"b64_json": "%%%"}, {"url": "data:image/webp;base64,UklGRg=="}]},
        )
        self.assertEqual(created, 2)
        artifacts = [item for item in items if isinstance(item, MediaArtifact)]
        blobs = [item for item in items if isinstance(item, MediaArtifactBlob)]
        self.assertEqual({blob.content.name for blob in blobs}, {"from_base64"})
        self.assertEqual([[arg.value for arg in blob.content.clauses] for blob in blobs], [["iVBO\nRw0KGgo="], ["UklGRg=="]])
        self.assertEqual([blob.artifact_id for blob in blobs], [artifact.id for artifact in artifacts])
        self.assertEqual({blob.user_id for blob in blobs}, {"u_test"})
        self.assertEqual(json.loads(artifacts[1].metadata_json)["content_type"], "image/webp")

    async def test_job_images_are_read_back_from_the_job_result(self) -> None:
        payload = {
            "data": [
                {"b64_json": "iVBORw0KGgo="},
                {"url": "https://cdn.example/a.png"},
                {"b64_json": "%%%"},
                {"b64_json": "UklGRg=="},
            ]
        }
        created, items = await self._record("image_job", payload)
        self.assertEqual(created, 3)
        self.assertFalse([item for item in items if isinstance(item, MediaArtifactBlob)])
        stored = json.dumps(payload)
        contents = {
            json.loads(item.metadata_json)["index"]: job_result_image(stored, json.loads(item.metadata_json)["index"])
            for item in items
            if item.url.startswith("/v1/media-artifacts/")
        }
        self.assertEqual(contents, {1: b"\x89PNG\r\n\x1a\n", 3: b"RIFF"})

    def test_job_result_image_handles_missing_images(self) -> None:
        for stored, index in ((None, 0), ("", 0), ("not json", 0), ("[]", 0), ('{"data": []}', 0),
                              ('{"data": [{"b64_json": "UklGRg=="}]}', 1), ('{"data": [{"b64_json": "UklGRg=="}]}', -1)):
            self.assertIsNone(job_result_image(stored, index), (stored, index))

    async def test_records_b64_image_as_short_content_url(self) -> None:
        created, items = await self._record("image_job", {"data": [{"b64_json": "iVBORw0KGgo="}]})
        self.assertEqual(created, 1)
        self.assertEqual(len(items), 1)
        artifact = items[0]
        self.assertIsInstance(artifact, MediaArtifact)
        self.assertTrue(artifact.url.startswith("/v1/media-artifacts/"))
        self.assertTrue(artifact.url.endswith("/content"))
        self.assertNotIn("iVBOR", artifact.url)
        metadata = json.loads(artifact.metadata_json)
        self.assertEqual(metadata["source"], "b64_json")
        self.assertEqual(metadata["content_type"], "image/png")
        self.assertEqual(artifact.cost_cents, 110)

    async def test_long_request_ids_fit_their_columns(self) -> None:
        session = _FakeSession()
        ids = ", ".join(f"req_{index}_{'x' * 60}" for index in range(4))
        await record_media_artifacts(
            session,
            user_id="u_test",
            api_key_id="k_test",
            media_type="image",
            endpoint="images/edits",
            model="gpt-image-2",
            provider_model="gpt-image-2",
            payload={"data": [{"url": "https://cdn.example/a.png"}]},
            source_type="request",
            source_id=ids,
            upstream_request_id=ids,
            route_reason="r" * 300,
        )
        artifact = session.items[0]
        for column in ("source_id", "upstream_request_id", "route_reason"):
            limit = MediaArtifact.__table__.c[column].type.length
            self.assertLessEqual(len(getattr(artifact, column)), limit, column)


if __name__ == "__main__":
    unittest.main()

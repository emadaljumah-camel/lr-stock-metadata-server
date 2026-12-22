from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from . import config, photo_metadata_adapter as adapter
from .structured_model import ModelTimeoutError


VALID_METADATA = {
    "title": "Stub waterfront skyline",
    "description": "A stub description used only to exercise response parsing.",
    "keywords": ["stub", "metadata", "test"],
    "editorial": False,
    "city": "Stub City",
    "country": "Stub Country",
    "selected_agency": "getty",
}


def preview_bytes(gps: bool = True) -> bytes:
    image = Image.new("RGB", (32, 24), "white")
    buffer = io.BytesIO()
    if gps:
        exif = Image.Exif()
        exif[0x8825] = {1: "N", 2: (1.0, 30.0, 0.0), 3: "E", 4: (2.0, 30.0, 0.0)}
        image.save(buffer, "JPEG", exif=exif)
    else:
        image.save(buffer, "JPEG")
    return buffer.getvalue()


class LocalMetadataParserTests(unittest.TestCase):
    def test_valid_reply_allows_empty_city_and_country(self) -> None:
        result = adapter._parse_local_metadata(
            {**VALID_METADATA, "city": "", "country": ""}
        )

        self.assertEqual(result.title, "Stub waterfront skyline")
        self.assertEqual(result.selected_agency, "getty")
        self.assertEqual((result.city, result.country), ("", ""))

    def test_invalid_replies_are_rejected(self) -> None:
        cases = {
            "blank title": {"title": "  "},
            "title not a string": {"title": 5},
            "blank description": {"description": ""},
            "no keywords": {"keywords": []},
            "blank keywords": {"keywords": ["", "  "]},
            "editorial not boolean": {"editorial": "false"},
            "unknown agency": {"selected_agency": "shutterstock"},
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                adapter._parse_local_metadata({**VALID_METADATA, **change})

    def test_missing_agency_is_rejected_instead_of_defaulted(self) -> None:
        data = dict(VALID_METADATA)
        del data["selected_agency"]

        with self.assertRaisesRegex(ValueError, "selected_agency"):
            adapter._parse_local_metadata(data)

    def test_schema_is_strict_and_lists_the_seven_fields(self) -> None:
        schema = adapter._local_metadata_response_format()["json_schema"]

        self.assertTrue(schema["strict"])
        self.assertFalse(schema["schema"]["additionalProperties"])
        self.assertEqual(sorted(schema["schema"]["required"]), sorted(VALID_METADATA))


class PreviewAndFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        for patcher in (
            patch.object(config, "CONFIG", {}),
            patch.object(adapter, "DEFAULT_HYBRID_METADATA_MODEL", "configured-model"),
            patch.object(adapter, "ALLOW_CLOUD_FALLBACK", False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def preview(self, data: bytes) -> str:
        path = Path(self.temporary.name) / "preview.jpg"
        path.write_bytes(data)
        return str(path)

    def test_stub_preview_has_readable_gps(self) -> None:
        path = Path(self.preview(preview_bytes()))

        self.assertEqual(adapter._extract_gps_from_image(path), (1.5, 2.5))

    def test_preview_without_gps_raises_its_own_error(self) -> None:
        with self.assertRaises(adapter.MissingGpsError):
            adapter.generate_metadata_for_image(
                self.preview(preview_bytes(gps=False)), "one.jpg"
            )

    def test_damaged_preview_raises_its_own_error(self) -> None:
        for data in (b"\xff\xd8\xffnot-an-image", preview_bytes()[:-200]):
            with self.subTest(size=len(data)):
                with self.assertRaises(adapter.UnreadablePreviewError):
                    adapter.generate_metadata_for_image(self.preview(data), "one.jpg")

    def test_missing_preview_is_unreadable(self) -> None:
        with self.assertRaises(adapter.UnreadablePreviewError):
            adapter.generate_metadata_for_image(
                str(Path(self.temporary.name) / "absent.jpg"), "one.jpg"
            )

    def _generate_with_failing_local_model(self, cloud_result):
        with (
            patch.object(adapter, "ALLOW_CLOUD_FALLBACK", True),
            patch.object(
                adapter,
                "call_hybrid_local_lm_for_metadata",
                side_effect=ModelTimeoutError("The model request timed out"),
            ),
            patch.object(
                adapter, "call_configured_cloud_fallback", return_value=cloud_result
            ),
        ):
            return adapter.generate_metadata_for_image(
                self.preview(preview_bytes()), "one.jpg"
            )

    def test_successful_cloud_fallback_is_kept(self) -> None:
        cloud = adapter.MetadataResult.from_model_data(VALID_METADATA)

        metadata = self._generate_with_failing_local_model((cloud, "ok_gemini", "", 0))

        self.assertTrue(metadata["reason"].startswith("ok_gemini; "))

    def test_failed_cloud_fallback_reports_the_local_failure_type(self) -> None:
        with self.assertRaises(ModelTimeoutError):
            self._generate_with_failing_local_model((None, "gemini_error", "no", 0))


if __name__ == "__main__":
    unittest.main()

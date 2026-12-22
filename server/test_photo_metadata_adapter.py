from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from . import photo_metadata_adapter
from .photo_metadata_adapter import (
    MetadataConfigurationError,
    call_hybrid_local_lm_for_metadata,
)


VALID_METADATA = {
    "title": "Stub waterfront skyline",
    "description": "A stub description used only to exercise response parsing.",
    "keywords": ["stub", "metadata", "test"],
    "editorial": False,
    "city": "Stub City",
    "country": "Stub Country",
    "selected_agency": "getty",
}


class RecordingCompletions:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        message = SimpleNamespace(
            content=self.content,
            reasoning_content=None,
            reasoning=None,
            text=None,
        )
        choice = SimpleNamespace(message=message, finish_reason="stop")
        return SimpleNamespace(choices=[choice], usage=None)


class RecordingClient:
    def __init__(self, content: str = json.dumps(VALID_METADATA)) -> None:
        self.chat = SimpleNamespace(completions=RecordingCompletions(content))


class HybridLocalMetadataRequestTests(unittest.TestCase):
    def _call_adapter(self, client: RecordingClient, configured_temperature):
        def stub_setting(path, default=None, *env_names):
            if path == "models.hybrid_metadata_temperature":
                return default if configured_temperature is None else configured_temperature
            return default

        with tempfile.TemporaryDirectory() as tmp:
            base_folder = Path(tmp)
            image_path = base_folder / "stub_photo.jpg"
            image_path.write_bytes(b"stub")
            with (
                patch.object(photo_metadata_adapter, "setting", side_effect=stub_setting),
                patch.object(photo_metadata_adapter, "create_resized_jpeg", return_value=image_path),
                patch.object(photo_metadata_adapter, "encode_image_to_base64", return_value="stub-base64"),
                patch.object(photo_metadata_adapter, "_reverse_geocode_gps", return_value={}),
                patch.object(photo_metadata_adapter, "_fetch_wikipedia_nearby_candidates", return_value=[]),
            ):
                return call_hybrid_local_lm_for_metadata(
                    client=client,
                    metadata_model="qwen/qwen4-35b-a3b",
                    image_path=image_path,
                    base_folder=base_folder,
                    gps_lat=1.5,
                    gps_lon=2.5,
                    date_str="2026-01-01",
                    agency_style="generic",
                    exif_data={},
                )

    def test_local_request_uses_configured_temperature_and_parses_valid_metadata(self) -> None:
        client = RecordingClient()
        result, status, raw = self._call_adapter(client, 1.0)

        self.assertEqual(status, "ok_hybrid_local_lm")
        self.assertIsNotNone(result)
        self.assertEqual(result.title, "Stub waterfront skyline")
        self.assertEqual(result.city, "Stub City")
        self.assertEqual(result.selected_agency, "getty")
        self.assertIn("\"title\"", raw)

        self.assertEqual(len(client.chat.completions.calls), 1)
        request = client.chat.completions.calls[0]
        self.assertEqual(request["temperature"], 1.0)
        self.assertNotIn("max_tokens", request)
        self.assertEqual(request["model"], "qwen/qwen4-35b-a3b")
        self.assertEqual(sorted(request), ["messages", "model", "temperature"])

    def test_local_request_falls_back_to_default_temperature_when_key_absent(self) -> None:
        client = RecordingClient()
        result, status, _raw = self._call_adapter(client, None)

        self.assertEqual(status, "ok_hybrid_local_lm")
        self.assertIsNotNone(result)
        request = client.chat.completions.calls[0]
        self.assertEqual(request["temperature"], 0.2)
        self.assertNotIn("max_tokens", request)

    def test_local_request_preserves_explicit_zero_temperature(self) -> None:
        client = RecordingClient()
        result, status, _raw = self._call_adapter(client, 0.0)

        self.assertEqual(status, "ok_hybrid_local_lm")
        self.assertIsNotNone(result)
        request = client.chat.completions.calls[0]
        self.assertEqual(request["temperature"], 0.0)
        self.assertIsInstance(request["temperature"], float)
        self.assertNotIn("max_tokens", request)

    def test_malformed_temperature_raises_configuration_error_without_sending(self) -> None:
        for malformed in ("warm", True):
            with self.subTest(value=malformed):
                client = RecordingClient()
                with self.assertRaises(MetadataConfigurationError) as caught:
                    self._call_adapter(client, malformed)
                self.assertIn("hybrid_metadata_temperature", str(caught.exception))
                self.assertEqual(client.chat.completions.calls, [])

CHILD_SCRIPT = r"""
import json
from pathlib import Path
from types import SimpleNamespace

import server.photo_metadata_adapter as adapter

adapter.create_resized_jpeg = lambda path, base: path
adapter.encode_image_to_base64 = lambda path: "stub"
adapter._reverse_geocode_gps = lambda *args, **kwargs: {}
adapter._fetch_wikipedia_nearby_candidates = lambda *args, **kwargs: []

captured = {}


class Completions:
    def create(self, **kwargs):
        captured["temperature"] = kwargs.get("temperature")
        captured["has_max_tokens"] = "max_tokens" in kwargs
        content = json.dumps(
            {
                "title": "Stub",
                "description": "Stub",
                "keywords": ["stub"],
                "editorial": False,
                "city": "Stub",
                "country": "Stub",
                "selected_agency": "getty",
            }
        )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=content),
                )
            ]
        )


class Client:
    def __init__(self):
        self.chat = SimpleNamespace(completions=Completions())


result, status, raw = adapter.call_hybrid_local_lm_for_metadata(
    client=Client(),
    metadata_model="qwen/qwen4-35b-a3b",
    image_path=Path("stub.jpg"),
    base_folder=Path("."),
    gps_lat=1.0,
    gps_lon=2.0,
    date_str="2026-01-01",
    agency_style="generic",
)
print(
    json.dumps(
        {
            "temperature": captured.get("temperature"),
            "has_max_tokens": captured.get("has_max_tokens"),
            "status": status,
        }
    )
)
"""


class RealSettingLookupTests(unittest.TestCase):
    def _run_real_lookup(self, config_yaml: str, env_temperature: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.yaml"
            config_path.write_text(config_yaml, encoding="utf-8")
            env = os.environ.copy()
            env["LR_METADATA_CONFIG"] = str(config_path)
            env["HYBRID_METADATA_TEMPERATURE"] = env_temperature
            completed = subprocess.run(
                [sys.executable, "-c", CHILD_SCRIPT],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr[-800:])
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def test_real_lookup_falls_back_to_default_despite_conflicting_environment(self) -> None:
        payload = self._run_real_lookup("", "1.7")

        self.assertEqual(payload["temperature"], 0.2)
        self.assertFalse(payload["has_max_tokens"])
        self.assertEqual(payload["status"], "ok_hybrid_local_lm")

    def test_real_lookup_uses_yaml_value_despite_conflicting_environment(self) -> None:
        payload = self._run_real_lookup(
            "models:\n  hybrid_metadata_temperature: 1.0\n", "1.7"
        )

        self.assertEqual(payload["temperature"], 1.0)
        self.assertFalse(payload["has_max_tokens"])

    def test_real_lookup_preserves_explicit_zero_despite_conflicting_environment(self) -> None:
        payload = self._run_real_lookup(
            "models:\n  hybrid_metadata_temperature: 0.0\n", "1.7"
        )

        self.assertEqual(payload["temperature"], 0.0)
        self.assertFalse(payload["has_max_tokens"])


if __name__ == "__main__":
    unittest.main()

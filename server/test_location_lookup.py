"""Location lookup failures, injected where the lookups open their connection.

The real lookups, adapter and runner are used. Nothing is sent over a network
and nothing waits.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

from PIL import Image

from . import photo_metadata_adapter as adapter
from .test_job_reliability import PHOTO, REVIEW, ReliabilityTestCase
from .test_photo_metadata_adapter import preview_bytes


NOMINATIM = "nominatim"
WIKIPEDIA = "wikipedia"
NAMES = {NOMINATIM: "Nominatim", WIKIPEDIA: "Wikipedia"}
NOMINATIM_URL = "https://nominatim.test/reverse"
WIKIPEDIA_URL = "https://wikipedia.test/w/api.php"

ADDRESS_REPLY = {
    "display_name": "Stub Quay, Stub City, Stub Country",
    "name": "Stub Quay",
    "type": "pedestrian",
    "category": "highway",
    "address": {
        "road": "Stub Quay",
        "city": "Stub City",
        "state": "Stub State",
        "country": "Stub Country",
        "country_code": "sc",
    },
}
NEARBY_REPLY = {
    "query": {"geosearch": [{"title": "Stub Tower", "dist": 120.5, "pageid": 7}]}
}

# Failure outcome and the reason it is reported with. All of these are retried.
TRANSIENT = {
    "read timeout": ("timeout", "timed out"),
    "connect timeout": ("connect_timeout", "timed out"),
    "refused": ("refused", "connection error"),
    "broken reply": ("incomplete", "connection error"),
    "HTTP 500": (500, "HTTP 500"),
    "HTTP 503": (503, "HTTP 503"),
    "not JSON": (b"<html>busy</html>", "unusable reply"),
    "a JSON list": ([], "unusable reply"),
}
UNUSABLE = {
    NOMINATIM: {
        "error reply": {"error": "Bandwidth limit exceeded"},
        "error object": {"error": {"code": 500, "message": "Internal error"}},
    },
    WIKIPEDIA: {
        "error reply": {"error": {"code": "ratelimited"}},
        "no query": {"batchcomplete": ""},
        "query not an object": {"query": []},
        "no geosearch": {"query": {}},
        "geosearch not a list": {"query": {"geosearch": None}},
        "item not an object": {"query": {"geosearch": ["Stub Tower"]}},
        "distance not a number": {"query": {"geosearch": [{"title": "T", "dist": "x"}]}},
    },
}


def preview_at(minutes: int) -> bytes:
    """A preview at its own position, so that nothing is shared between photos."""
    image = Image.new("RGB", (32, 24), "white")
    exif = Image.Exif()
    exif[0x8825] = {
        1: "N",
        2: (1.0, float(minutes), 0.0),
        3: "E",
        4: (2.0, 30.0, 0.0),
    }
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


class FakeLocationServices:
    """Answers lookups from a per-service script; unscripted lookups succeed."""

    def __init__(self) -> None:
        self.script: dict[str, list] = {NOMINATIM: [], WIKIPEDIA: []}
        self.requests: list[str] = []

    def count(self, service: str) -> int:
        return self.requests.count(service)

    def urlopen(self, request, timeout):
        url = request.full_url
        service = NOMINATIM if url.startswith(NOMINATIM_URL) else WIKIPEDIA
        self.requests.append(service)
        pending = self.script[service]
        outcome = pending.pop(0) if pending else "ok"
        if outcome == "timeout":
            raise TimeoutError("The read operation timed out")
        if outcome == "connect_timeout":
            raise urllib.error.URLError(TimeoutError("timed out"))
        if outcome == "refused":
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        if outcome == "incomplete":
            raise http.client.IncompleteRead(b"{")
        if isinstance(outcome, int):
            raise urllib.error.HTTPError(url, outcome, f"failed: {url}", {}, None)
        if outcome == "ok":
            outcome = ADDRESS_REPLY if service == NOMINATIM else NEARBY_REPLY
        if not isinstance(outcome, bytes):
            outcome = json.dumps(outcome).encode("utf-8")
        return io.BytesIO(outcome)


class LookupTestCase(ReliabilityTestCase):
    def setUp(self) -> None:
        self.services = FakeLocationServices()
        for cache in (adapter._reverse_geocode_cache, adapter._wikipedia_geosearch_cache):
            cache.clear()
            self.addCleanup(cache.clear)
        sleeper = patch.object(adapter.time, "sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        super().setUp()

    def lookup_patchers(self) -> list:
        return [
            patch("urllib.request.urlopen", self.services.urlopen),
            patch.object(adapter, "NOMINATIM_REVERSE_URL", NOMINATIM_URL),
            patch.object(adapter, "WIKIPEDIA_GEOSEARCH_URL", WIKIPEDIA_URL),
        ]

    def make_spread_job(self, count: int) -> str:
        return self.make_job(count, {n: preview_at(n) for n in range(1, count + 1)})

    def error(self, photo: int, service: str, reason: str) -> str:
        return f"p{photo}.jpg: Location lookup failed ({NAMES[service]}): {reason}"

    def saved(self, job_id: str) -> list[str]:
        return sorted(self.store.load_checkpoint(job_id))


class RetryTests(LookupTestCase):
    def cases(self):
        for service in (NOMINATIM, WIKIPEDIA):
            for name, case in TRANSIENT.items():
                yield service, name, case
            for name, reply in UNUSABLE[service].items():
                yield service, name, (reply, "unusable reply")

    def test_two_failed_attempts_fail_the_photo_before_the_model(self) -> None:
        for service, name, (outcome, reason) in self.cases():
            with self.subTest(service=service, case=name):
                self.setUp()
                job_id = self.make_job(1)
                self.services.script[service] = [outcome, outcome]

                status = self.run_job(job_id)

                self.assert_resumable_failure(status)
                self.assertEqual(status["errors"], [self.error(1, service, reason)])
                self.assertEqual(self.services.count(service), 2)
                self.sleep.assert_called_once_with(2.0)
                self.assertEqual(self.server.requests, [])

    def test_second_attempt_is_used(self) -> None:
        for service, name, (outcome, _) in self.cases():
            with self.subTest(service=service, case=name):
                self.setUp()
                job_id = self.make_job(1)
                self.services.script[service] = [outcome]

                status = self.run_job(job_id)

                self.assertEqual(status["status"], "completed")
                self.assertEqual(self.services.count(service), 2)
                self.sleep.assert_called_once_with(2.0)
                prompt = self.server.requests[0][1]["messages"][1]["content"][1]["text"]
                self.assertIn('"city": "Stub City"', prompt)
                self.assertIn('"name": "Stub Tower"', prompt)

    def test_client_errors_are_not_retried(self) -> None:
        for service in (NOMINATIM, WIKIPEDIA):
            for code in (400, 403, 404, 429):
                with self.subTest(service=service, code=code):
                    self.setUp()
                    job_id = self.make_job(1)
                    self.services.script[service] = [code]

                    status = self.run_job(job_id)

                    self.assert_resumable_failure(status)
                    self.assertEqual(
                        status["errors"], [self.error(1, service, f"HTTP {code}")]
                    )
                    self.assertEqual(self.services.count(service), 1)
                    self.sleep.assert_not_called()
                    self.assertEqual(self.server.requests, [])

    def test_invalid_service_address_is_not_repeated_in_the_error(self) -> None:
        for service, setting_name in (
            (NOMINATIM, "NOMINATIM_REVERSE_URL"),
            (WIKIPEDIA, "WIKIPEDIA_GEOSEARCH_URL"),
        ):
            with self.subTest(service):
                self.setUp()
                job_id = self.make_job(1)

                with patch.object(adapter, setting_name, "no-scheme"):
                    status = self.run_job(job_id)

                self.assertEqual(
                    status["errors"],
                    [self.error(1, service, "invalid service address")],
                )
                self.sleep.assert_not_called()


class MemoryTests(LookupTestCase):
    def test_failure_is_asked_again_by_the_next_photo(self) -> None:
        for service in (NOMINATIM, WIKIPEDIA):
            with self.subTest(service):
                self.setUp()
                job_id = self.make_job(2)
                self.services.script[service] = ["timeout", "timeout"]

                self.run_job(job_id)

                self.assertEqual(self.services.count(service), 3)
                self.assertEqual(self.saved(job_id), ["photo-2"])

    def test_success_is_remembered(self) -> None:
        job_id = self.make_job(2)

        self.assertEqual(self.run_job(job_id)["status"], "completed")

        self.assertEqual(self.services.count(NOMINATIM), 1)
        self.assertEqual(self.services.count(WIKIPEDIA), 1)

    def test_answers_without_a_location_continue_and_are_remembered(self) -> None:
        cases = {
            "unable to geocode": (NOMINATIM, {"error": "Unable to geocode"}),
            "no address": (NOMINATIM, {"display_name": "Open sea"}),
            "nothing nearby": (WIKIPEDIA, {"query": {"geosearch": []}}),
        }
        for name, (service, reply) in cases.items():
            with self.subTest(name):
                self.setUp()
                job_id = self.make_job(2)
                self.services.script[service] = [reply]

                status = self.run_job(job_id)

                self.assertEqual(status["status"], "completed")
                self.assertEqual(self.services.count(service), 1)
                self.assertEqual(self.server.count(PHOTO), 2)
                self.sleep.assert_not_called()


class JobTests(LookupTestCase):
    def test_no_cloud_fallback_after_a_lookup_failure(self) -> None:
        for service in (NOMINATIM, WIKIPEDIA):
            with self.subTest(service):
                self.setUp()
                job_id = self.make_job(1)
                self.services.script[service] = [429]

                with (
                    patch.object(adapter, "ALLOW_CLOUD_FALLBACK", True),
                    patch.object(adapter, "call_configured_cloud_fallback") as cloud,
                ):
                    status = self.run_job(job_id)

                self.assertEqual(status["errors"], [self.error(1, service, "HTTP 429")])
                cloud.assert_not_called()
                self.assertEqual(self.server.requests, [])

    def test_other_photos_are_saved_and_resume_runs_only_the_failed_ones(self) -> None:
        job_id = self.make_spread_job(5)
        self.services.script[NOMINATIM] = ["ok", 429, "ok", 404]

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(
            status["errors"],
            [
                self.error(2, NOMINATIM, "HTTP 429"),
                self.error(4, NOMINATIM, "HTTP 404"),
            ],
        )
        self.assertEqual(self.saved(job_id), ["photo-1", "photo-3", "photo-5"])
        self.assertEqual(self.server.count(PHOTO), 3)
        self.assertEqual(self.server.count(REVIEW), 0)

        status = self.run_job(job_id)

        self.assertEqual(status["status"], "completed")
        self.assertEqual(self.server.count(PHOTO), 5)
        self.assertEqual(self.server.count(REVIEW), 1)
        self.assertEqual(self.services.count(NOMINATIM), 7)

    def test_outage_stops_the_job_and_recovery_completes_it(self) -> None:
        job_id = self.make_spread_job(5)
        self.services.script[NOMINATIM] = ["refused"] * 6

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(
            status["errors"],
            [
                "Stopped after 3 consecutive photos failed by model timeout or "
                "location lookup. Photos not attempted: 2",
                *(self.error(n, NOMINATIM, "connection error") for n in (1, 2, 3)),
            ],
        )
        self.assertEqual(self.services.count(NOMINATIM), 6)
        self.assertEqual(self.server.requests, [])

        self.assertEqual(self.run_job(job_id)["status"], "completed")
        self.assertEqual(self.server.count(PHOTO), 5)

    def test_lookup_failures_and_model_timeouts_are_counted_together(self) -> None:
        job_id = self.make_spread_job(5)
        self.services.script[NOMINATIM] = [429, "ok", 429]
        self.server.script[PHOTO] = ["timeout"]

        status = self.run_job(job_id)

        self.assertTrue(status["errors"][0].startswith("Stopped after 3 consecutive"))
        self.assertTrue(status["errors"][0].endswith("Photos not attempted: 2"))
        self.assertEqual(
            [line.split(":")[0] for line in status["errors"][1:]],
            ["p1.jpg", "p2.jpg", "p3.jpg"],
        )

    def test_a_success_between_failures_resets_the_count(self) -> None:
        job_id = self.make_spread_job(5)
        self.services.script[NOMINATIM] = [429, 429, "ok", 429, 429]

        status = self.run_job(job_id)

        self.assertEqual(self.services.count(NOMINATIM), 5)
        self.assertEqual(len(status["errors"]), 4)
        self.assertNotIn("consecutive", " ".join(status["errors"]))


class PromptTests(LookupTestCase):
    def test_prompt_for_a_successful_lookup_is_unchanged(self) -> None:
        """The digest was recorded from version 1.3.0, before lookups could fail.

        Update it only for a deliberate change to the prompt.
        """
        job_id = self.make_job(1, {1: preview_bytes()})

        self.assertEqual(self.run_job(job_id)["status"], "completed")

        system, user = self.server.requests[0][1]["messages"]
        text = system["content"] + "\x00" + user["content"][1]["text"]
        self.assertEqual(
            hashlib.sha256(text.encode("utf-8")).hexdigest(), "8bc7a24e0b636a05f8f4c0693251f0bfbb6a3685871205f79aac481641aa656f",
        )


if __name__ == "__main__":
    unittest.main()

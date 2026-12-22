"""Job behavior with failures injected at the HTTP transport of the OpenAI client.

The real client, structured call, adapter, agency reviewer and runner are used,
so the client's own timeout and retry behavior is exercised. Nothing is sent
over a network and nothing waits.
"""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import openai

from . import config, photo_metadata_adapter as adapter
from .job_models import CreateJobRequest, JobPhoto
from .job_runner import JobRunner
from .job_store import JobStore
from .test_photo_metadata_adapter import VALID_METADATA, preview_bytes


PHOTO = "photo_metadata"
REVIEW = "agency_review_decisions"
RECOVERY = "commercial_recovery_decisions"
DEDUP = "agency_duplicate_groups"
CONFIRMATION = "agency_duplicate_confirmation"

ADOBE = {"selected_agency": "adobe_shutterstock", "technical_score": 80, "getty_score": 60}
NEAR_MISS = {"selected_agency": "adobe_shutterstock", "technical_score": 85, "getty_score": 70}
GETTY = {"selected_agency": "getty", "technical_score": 90, "getty_score": 90}

# Captured before any patching, so that repeating setUp doesn't wrap the fake.
REAL_OPENAI = openai.OpenAI


class FakeModelServer:
    """Answers requests from a per-schema script; unscripted requests succeed."""

    def __init__(self) -> None:
        self.script: dict[str, list] = {}
        self.requests: list[tuple[str, dict, dict]] = []
        self.clients: list = []
        self.scores = ADOBE
        self.model: str | None = "reported-model"
        self.reason = "visible evidence"
        self.group_duplicates = False

    def count(self, name: str) -> int:
        return sum(request[0] == name for request in self.requests)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        self.requests.append((name, body, request.extensions["timeout"]))
        pending = self.script.get(name)
        outcome = pending.pop(0) if pending else "ok"
        if outcome == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if outcome == "connect_timeout":
            raise httpx.ConnectTimeout("no route", request=request)
        if outcome == "refused":
            raise httpx.ConnectError("refused", request=request)
        if outcome == "http_error":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        if outcome == "invalid":
            content = "{broken"
        elif isinstance(outcome, dict):
            content = json.dumps(outcome)
        else:
            content = json.dumps(self._valid_reply(name, body))
        payload = {
            "id": "reply",
            "object": "chat.completion",
            "created": 0,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
        }
        if self.model:
            payload["model"] = self.model
        return httpx.Response(200, json=payload)

    def _valid_reply(self, name: str, body: dict) -> dict:
        if name == PHOTO:
            return VALID_METADATA
        ids = [
            part["text"].split(";")[0].removeprefix("PHOTO_ID: ")
            for part in body["messages"][1]["content"]
            if part.get("text", "").startswith("PHOTO_ID: ")
        ]
        if name == DEDUP:
            if not self.group_duplicates:
                return {"duplicate_groups": []}
            return {
                "duplicate_groups": [
                    {
                        "sequence_id": "same",
                        "photo_ids": ["photo-1", "photo-2"],
                        "maximum_to_keep": 1,
                        "reason": "same scene",
                    }
                ]
            }
        if name == CONFIRMATION:
            return {"same_sequence": True, "keep_photo_ids": ids[:1], "reason": "same"}
        return {
            "decisions": [
                {
                    "photo_id": photo_id,
                    **self.scores,
                    "differentiated": True,
                    "getty_usage": "commercial",
                    "reason": self.reason,
                }
                for photo_id in ids
            ]
        }


class ReliabilityTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.server = FakeModelServer()
        self.agency_config: dict = {"model": "configured-model"}
        self.models_config: dict = {"lm_studio_base_url": "http://lm.test/v1"}

        def client_over_fake_transport(**kwargs):
            transport = httpx.MockTransport(self.server.handle)
            client = REAL_OPENAI(http_client=httpx.Client(transport=transport), **kwargs)
            self.server.clients.append(client)
            return client

        for patcher in (
            patch("openai.OpenAI", client_over_fake_transport),
            patch.object(
                config,
                "CONFIG",
                {
                    "models": self.models_config,
                    "metadata": {"agency_review": self.agency_config},
                },
            ),
            patch.object(adapter, "DEFAULT_HYBRID_METADATA_MODEL", "configured-model"),
            patch.object(adapter, "DEFAULT_LM_STUDIO_BASE_URL", "http://lm.test/v1"),
            patch.object(adapter, "ALLOW_CLOUD_FALLBACK", False),
            *self.lookup_patchers(),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        logger = logging.getLogger("test-job-reliability")
        logger.disabled = True
        self.store = JobStore(Path(self.temporary.name))
        self.runner = JobRunner(self.store, 1, logger)
        self.addCleanup(self.runner.executor.shutdown, wait=True)

    def lookup_patchers(self) -> list:
        """Location lookups are stubbed here; test_location_lookup runs them."""
        return [
            patch.object(adapter, "_reverse_geocode_gps", return_value={}),
            patch.object(adapter, "_fetch_wikipedia_nearby_candidates", return_value=[]),
        ]

    def make_job(self, count: int, previews: dict[int, bytes] | None = None) -> str:
        job_id, _ = self.store.create_job(
            CreateJobRequest(
                client_job_id="job",
                photos=[
                    JobPhoto(photo_id=f"photo-{n}", original_filename=f"p{n}.jpg")
                    for n in range(1, count + 1)
                ],
            )
        )
        good = preview_bytes()
        for n in range(1, count + 1):
            self.store.save_preview_bytes(job_id, f"photo-{n}", (previews or {}).get(n, good))
        return job_id

    def run_job(self, job_id: str) -> dict:
        self.runner.process(job_id)
        return self.store.get_status(job_id)

    def assert_resumable_failure(self, status: dict) -> None:
        self.assertEqual(status["status"], "failed")
        self.assertTrue(status["resumable"])


class PhotoFailureTests(ReliabilityTestCase):
    def test_photo_timeout_makes_one_request_and_is_recorded(self) -> None:
        job_id = self.make_job(1)
        self.server.script[PHOTO] = ["timeout"]

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(status["errors"], ["p1.jpg: The model request timed out"])
        self.assertEqual(self.server.count(PHOTO), 1)
        diagnostics = json.loads(
            (self.store.job_dir(job_id) / "model_failures.json").read_text("utf-8")
        )
        self.assertEqual(
            [event["task"] for event in diagnostics["events"]], ["metadata/photo-1"]
        )

    def test_second_attempt_can_succeed(self) -> None:
        without_agency = {k: v for k, v in VALID_METADATA.items() if k != "selected_agency"}
        for first_reply in ("invalid", without_agency):
            with self.subTest(first_reply=str(first_reply)[:20]):
                self.setUp()
                job_id = self.make_job(1)
                self.server.script[PHOTO] = [first_reply]

                status = self.run_job(job_id)

                self.assertEqual(status["status"], "completed")
                self.assertEqual(self.server.count(PHOTO), 2)
                first, second = [r[1] for r in self.server.requests if r[0] == PHOTO]
                self.assertEqual(len(second["messages"]), len(first["messages"]) + 1)

    def test_invalid_reply_stops_after_three_attempts(self) -> None:
        job_id = self.make_job(1)
        self.server.script[PHOTO] = ["invalid"] * 3

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(self.server.count(PHOTO), 3)
        self.assertTrue(
            status["errors"][0].startswith("p1.jpg: metadata failed after 3 attempts")
        )

    def test_failures_leave_other_photos_saved_and_skip_agency_review(self) -> None:
        job_id = self.make_job(
            5, {2: preview_bytes(gps=False), 4: b"\xff\xd8\xffdamaged"}
        )

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(len(status["errors"]), 2)
        self.assertTrue(status["errors"][0].startswith("p2.jpg: GPS "))
        self.assertEqual(status["errors"][1], "p4.jpg: The exported preview can't be read.")
        self.assertEqual(
            sorted(self.store.load_checkpoint(job_id)), ["photo-1", "photo-3", "photo-5"]
        )
        self.assertEqual(status["progress"]["processed_photos"], 3)
        self.assertEqual(self.server.count(REVIEW), 0)

    def test_three_consecutive_timeouts_stop_the_job(self) -> None:
        job_id = self.make_job(5)
        self.server.script[PHOTO] = ["timeout"] * 3

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(self.server.count(PHOTO), 3)
        self.assertEqual(
            status["errors"][0],
            "Stopped after 3 consecutive photos failed by model timeout or "
            "location lookup. Photos not attempted: 2",
        )
        self.assertEqual(
            [line.split(":")[0] for line in status["errors"][1:]],
            ["p1.jpg", "p2.jpg", "p3.jpg"],
        )

    def test_any_other_outcome_resets_the_timeout_count(self) -> None:
        cases = {
            "success": ["timeout", "timeout", "ok", "timeout", "timeout"],
            "invalid": ["timeout", "timeout", *["invalid"] * 3, "timeout", "timeout"],
        }
        for name, script in cases.items():
            with self.subTest(name):
                self.setUp()
                job_id = self.make_job(5)
                self.server.script[PHOTO] = list(script)

                status = self.run_job(job_id)

                self.assertEqual(self.server.count(PHOTO), len(script))
                self.assertNotIn("consecutive", " ".join(status["errors"]))

    def test_unavailable_server_stops_after_one_request_naming_the_photo(self) -> None:
        for outcome in ("refused", "connect_timeout", "http_error"):
            with self.subTest(outcome):
                self.setUp()
                job_id = self.make_job(3)
                self.server.script[PHOTO] = [outcome]

                status = self.run_job(job_id)

                self.assert_resumable_failure(status)
                self.assertEqual(len(self.server.requests), 1)
                self.assertEqual(len(status["errors"]), 1)
                self.assertTrue(status["errors"][0].startswith("p1.jpg: "))

    def test_job_stopping_error_keeps_earlier_photo_errors(self) -> None:
        job_id = self.make_job(3)
        self.server.script[PHOTO] = ["timeout", "refused"]

        status = self.run_job(job_id)

        self.assertEqual(
            status["errors"],
            [
                "p1.jpg: The model request timed out",
                "p2.jpg: Could not connect to the model server",
            ],
        )

    def test_resume_requests_only_unfinished_photos_then_reviews(self) -> None:
        job_id = self.make_job(3)
        self.server.script[PHOTO] = ["ok", "timeout"]
        self.assert_resumable_failure(self.run_job(job_id))
        self.assertEqual(self.server.count(PHOTO), 3)

        status = self.run_job(job_id)

        self.assertEqual(status["status"], "completed")
        self.assertEqual(self.server.count(PHOTO), 4)
        self.assertEqual(self.server.count(REVIEW), 1)


class RequestSettingTests(ReliabilityTestCase):
    def test_requests_carry_schema_and_timeout_but_no_generation_settings(self) -> None:
        for configured in (False, True):
            with self.subTest(configured=configured):
                self.setUp()
                if configured:
                    self.models_config["request_timeout_seconds"] = 30
                    self.agency_config["request_timeout_seconds"] = 60
                job_id = self.make_job(2)
                self.server.scores = GETTY
                self.server.group_duplicates = True

                self.assertEqual(self.run_job(job_id)["status"], "completed")

                photo_timeout, agency_timeout = (30, 60) if configured else (180, 900)
                names = {request[0] for request in self.server.requests}
                self.assertEqual(names, {PHOTO, REVIEW, DEDUP, CONFIRMATION})
                for name, body, timeout in self.server.requests:
                    self.assertEqual(
                        sorted(body), ["messages", "model", "response_format"]
                    )
                    self.assertTrue(body["response_format"]["json_schema"]["strict"])
                    self.assertEqual(timeout["connect"], 5.0)
                    self.assertEqual(
                        timeout["read"],
                        photo_timeout if name == PHOTO else agency_timeout,
                    )
                self.assertEqual({c.max_retries for c in self.server.clients}, {0})

    def test_retired_settings_in_a_private_file_still_load(self) -> None:
        path = Path(self.temporary.name) / "private.yaml"
        path.write_text(
            "models:\n"
            "  lm_studio_base_url: http://lm.test/v1\n"
            "  hybrid_metadata_temperature: warm\n"
            "metadata:\n"
            "  agency_review:\n"
            "    model: configured-model\n"
            "    temperature: warm\n"
            "    retry_temperature: true\n"
            "    model_retry_max_tokens: 8000\n",
            encoding="utf-8",
        )
        with patch.object(config, "CONFIG_PATH", path):
            loaded = config._load_config()
        job_id = self.make_job(1)

        with patch.object(config, "CONFIG", loaded):
            status = self.run_job(job_id)

        self.assertEqual(status["status"], "completed")

    def test_invalid_photo_timeout_sends_nothing(self) -> None:
        for value in (0, -1, "soon", True, float("inf"), float("nan")):
            with self.subTest(value=value):
                self.setUp()
                self.models_config["request_timeout_seconds"] = value
                job_id = self.make_job(1)

                status = self.run_job(job_id)

                self.assert_resumable_failure(status)
                self.assertIn("models.request_timeout_seconds", status["errors"][0])
                self.assertEqual(self.server.requests, [])

    def test_invalid_agency_timeout_sends_no_agency_request(self) -> None:
        self.agency_config["request_timeout_seconds"] = 0
        job_id = self.make_job(1)

        with self.assertRaisesRegex(RuntimeError, "request_timeout_seconds"):
            self.runner.process(job_id)

        self.assertEqual(self.server.count(REVIEW), 0)


class AgencyFailureTests(ReliabilityTestCase):
    def test_every_agency_call_times_out_after_one_request(self) -> None:
        cases = {
            REVIEW: (ADOBE, False),
            RECOVERY: (NEAR_MISS, False),
            DEDUP: (GETTY, False),
            CONFIRMATION: (GETTY, True),
        }
        for name, (scores, group) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.server.scores = scores
                self.server.group_duplicates = group
                self.server.script[name] = ["timeout"]
                job_id = self.make_job(2)

                status = self.run_job(job_id)

                self.assert_resumable_failure(status)
                self.assertEqual(self.server.count(name), 1)
                self.assertEqual(
                    [line.split(":")[0] for line in status["errors"]],
                    ["p1.jpg", "p2.jpg"],
                )
                self.assertIn("timed out during", status["errors"][0])

    def test_timeout_keeps_completed_batches_and_is_not_split(self) -> None:
        self.agency_config.update(batch_size=2, batch_overlap=0)
        self.server.script[REVIEW] = ["ok", "timeout"]
        self.server.model = "model-a"
        job_id = self.make_job(4)

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(self.server.count(REVIEW), 2)
        self.assertEqual(
            status["errors"],
            [
                f"p{n}.jpg: Agency review timed out during agency_review/window-0002"
                for n in (3, 4)
            ],
        )
        windows = self.store.load_agency_review(job_id)["windows"]
        self.assertEqual(list(windows), ["window-0001"])

        self.server.model = "model-b"
        status = self.run_job(job_id)

        self.assertEqual(status["status"], "completed")
        self.assertEqual(self.server.count(REVIEW), 3)
        self.assertEqual(self.server.count(PHOTO), 4)
        summary = self.store.load_agency_review(job_id)["summary"]
        self.assertEqual(summary["reported_models"], ["model-a", "model-b"])

    def test_single_photo_invalid_reply_names_the_photo(self) -> None:
        self.server.script[REVIEW] = ["invalid"] * 3
        job_id = self.make_job(1)

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertEqual(self.server.count(REVIEW), 3)
        self.assertEqual(len(status["errors"]), 1)
        self.assertTrue(
            status["errors"][0].startswith(
                "p1.jpg: Agency review reply stayed invalid during"
            )
        )


class ReportedModelTests(ReliabilityTestCase):
    def test_reported_name_survives_truncation(self) -> None:
        self.server.reason = "long " * 600
        job_id = self.make_job(1)

        def long_log(lat, lon, log_func=None):
            log_func("note " * 200)
            return {}

        # Long enough to truncate both the first-pass and the reviewed reason.
        with patch.object(adapter, "_reverse_geocode_gps", side_effect=long_log):
            self.run_job(job_id)

        reason = self.store.load_result(job_id).results[0].reason
        self.assertEqual(len(reason), 1000)
        self.assertIn("model=reported-model", reason)
        self.assertNotIn("configured-model", reason)
        summary = self.store.load_agency_review(job_id)["summary"]
        self.assertEqual(summary["reported_models"], ["reported-model"])

    def test_missing_name_is_said_to_be_missing(self) -> None:
        self.server.model = None
        job_id = self.make_job(1)

        self.run_job(job_id)

        reason = self.store.load_result(job_id).results[0].reason
        self.assertIn("model=not reported by the model server", reason)
        self.assertNotIn("configured-model", reason)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from . import main
from .job_models import CreateJobRequest, JobPhoto, JobProgress
from .job_runner import JobRunner
from .job_store import JobStore, PreviewConflictError


JPEG = b"\xff\xd8\xfftest-preview"
METADATA = {
    "title": "Test title",
    "description": "Test description",
    "keywords": ["test", "stock"],
    "agency_instruction": "agency:adobe_shutterstock",
    "editorial": False,
    "commercial": True,
    "reason": "test",
}


def job_request(job_id: str = "client-job-1") -> CreateJobRequest:
    return CreateJobRequest(
        client_job_id=job_id,
        catalog_path="catalog.lrcat",
        photos=[JobPhoto(photo_id="photo-1", original_filename="one.jpg")],
    )


class JobStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.temporary.name))

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_create_and_upload_are_idempotent(self) -> None:
        job_id, reused = self.store.create_job(job_request())
        repeated_id, repeated = self.store.create_job(job_request())
        encoded = base64.b64encode(JPEG).decode("ascii")
        digest, upload_reused = self.store.save_preview(job_id, "photo-1", encoded)
        repeated_digest, repeated_upload = self.store.save_preview(
            job_id, "photo-1", encoded
        )

        self.assertFalse(reused)
        self.assertTrue(repeated)
        self.assertEqual(repeated_id, job_id)
        self.assertFalse(upload_reused)
        self.assertTrue(repeated_upload)
        self.assertEqual(repeated_digest, digest)

    def test_changed_preview_is_rejected(self) -> None:
        job_id, _ = self.store.create_job(job_request())
        self.store.save_preview(
            job_id, "photo-1", base64.b64encode(JPEG).decode("ascii")
        )
        with self.assertRaises(PreviewConflictError):
            self.store.save_preview(
                job_id,
                "photo-1",
                base64.b64encode(JPEG + b"changed").decode("ascii"),
            )

    def test_binary_preview_preserves_bytes_and_matches_legacy_retry(self) -> None:
        job_id, _ = self.store.create_job(job_request())
        preview = JPEG + b"\x00Exif"
        digest, reused = self.store.save_preview_bytes(job_id, "photo-1", preview)
        repeated_digest, repeated = self.store.save_preview(
            job_id,
            "photo-1",
            base64.b64encode(preview).decode("ascii"),
        )

        self.assertFalse(reused)
        self.assertTrue(repeated)
        self.assertEqual(repeated_digest, digest)
        self.assertEqual(
            self.store.preview_path(job_id, "photo-1").read_bytes(), preview
        )

    def test_running_job_is_marked_interrupted_after_restart(self) -> None:
        job_id, _ = self.store.create_job(job_request())
        self.store.set_status(
            job_id, "running", JobProgress(stage="generating", total_photos=1)
        )

        self.assertEqual(self.store.mark_running_jobs_interrupted(), [job_id])
        status = self.store.get_status(job_id)
        self.assertEqual(status["status"], "interrupted")
        self.assertTrue(status["resumable"])

    def test_model_failures_are_persisted_and_bounded(self) -> None:
        job_id, _ = self.store.create_job(job_request())
        for attempt in range(105):
            self.store.save_model_failure(
                job_id,
                {
                    "task": "agency_review/window-0001",
                    "attempt": attempt,
                    "error": "invalid JSON",
                    "raw_response": "{broken}",
                },
            )

        payload = json.loads(
            (self.store.job_dir(job_id) / "model_failures.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(len(payload["events"]), 100)
        self.assertEqual(payload["events"][0]["attempt"], 5)
        self.assertIn("recorded_at", payload["events"][-1])


class JobRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.temporary.name))
        self.runner = JobRunner(self.store, 1, logging.getLogger("test-job-runner"))
        self.job_id, _ = self.store.create_job(job_request())
        self.store.save_preview(
            self.job_id, "photo-1", base64.b64encode(JPEG).decode("ascii")
        )

    def tearDown(self) -> None:
        self.runner.executor.shutdown(wait=True)
        self.temporary.cleanup()

    def test_process_checkpoints_and_completes_job(self) -> None:
        with (
            patch("server.job_runner.generate_metadata_for_image", return_value=METADATA),
            patch(
                "server.job_runner.review_agency_assignments",
                side_effect=lambda **kwargs: kwargs["results"],
            ) as review,
        ):
            self.runner.process(self.job_id)

        result = self.store.load_result(self.job_id)
        self.assertEqual(result.results[0].photo_id, "photo-1")
        self.assertEqual(result.results[0].title, "Test title")
        review.assert_called_once()
        self.assertTrue(callable(review.call_args.kwargs["diagnostics"]))
        self.assertEqual(self.store.get_status(self.job_id)["status"], "completed")


class JobEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.previous_store = main.JOB_STORE
        self.previous_runner = main.JOB_RUNNER
        main.JOB_STORE = JobStore(Path(self.temporary.name))
        main.JOB_RUNNER = Mock()

    def tearDown(self) -> None:
        main.JOB_STORE = self.previous_store
        main.JOB_RUNNER = self.previous_runner
        self.temporary.cleanup()

    def test_create_upload_and_queue_contract(self) -> None:
        main.JOB_RUNNER.queue.return_value = {
            "job_id": "endpoint-job",
            "status": "running",
        }
        with TestClient(main.app) as client:
            created = client.post(
                "/jobs", json=job_request("endpoint-job").model_dump(mode="json")
            )
            uploaded = client.post(
                "/jobs/endpoint-job/photos/photo-1/preview",
                json={"image_base64": base64.b64encode(JPEG).decode("ascii")},
            )
            queued = client.post("/jobs/endpoint-job/run")
            status = client.get("/jobs/endpoint-job/status")

        self.assertEqual(created.status_code, 200)
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(queued.status_code, 200)
        self.assertEqual(status.json()["status"], "created")
        main.JOB_RUNNER.queue.assert_called_once_with("endpoint-job")

    def test_unknown_job_returns_not_found(self) -> None:
        with TestClient(main.app) as client:
            response = client.get("/jobs/not-present/status")
        self.assertEqual(response.status_code, 404)

    def test_binary_upload_contract_and_legacy_retry(self) -> None:
        with TestClient(main.app) as client:
            client.post(
                "/jobs", json=job_request("binary-job").model_dump(mode="json")
            )
            uploaded = client.post(
                "/jobs/binary-job/photos/photo-1/preview/binary",
                content=JPEG + b"\x00Exif",
                headers={"Content-Type": "image/jpeg"},
            )
            repeated = client.post(
                "/jobs/binary-job/photos/photo-1/preview",
                json={
                    "image_base64": base64.b64encode(JPEG + b"\x00Exif").decode(
                        "ascii"
                    )
                },
            )
            invalid_type = client.post(
                "/jobs/binary-job/photos/photo-1/preview/binary",
                content=JPEG,
                headers={"Content-Type": "application/octet-stream"},
            )

        self.assertEqual(uploaded.status_code, 200)
        self.assertFalse(uploaded.json()["reused"])
        self.assertTrue(repeated.json()["reused"])
        self.assertEqual(invalid_type.status_code, 415)

    def test_failed_job_can_be_deleted(self) -> None:
        main.JOB_STORE.create_job(job_request("deletable-job"))
        main.JOB_STORE.set_status(
            "deletable-job", "failed", JobProgress(total_photos=1), errors=["bad GPS"]
        )
        with TestClient(main.app) as client:
            response = client.delete("/jobs/deletable-job")
            status = client.get("/jobs/deletable-job/status")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["deleted"])
        self.assertEqual(status.status_code, 404)

    def test_running_job_cannot_be_deleted(self) -> None:
        main.JOB_STORE.create_job(job_request("running-job"))
        with TestClient(main.app) as client:
            main.JOB_STORE.set_status(
                "running-job", "running", JobProgress(total_photos=1)
            )
            response = client.delete("/jobs/running-job")
        self.assertEqual(response.status_code, 409)

    def test_startup_marks_a_running_job_interrupted(self) -> None:
        main.JOB_STORE.create_job(job_request("running-job"))
        main.JOB_STORE.set_status(
            "running-job", "running", JobProgress(total_photos=1)
        )
        with TestClient(main.app) as client:
            status = client.get("/jobs/running-job/status")
        self.assertEqual(status.json()["status"], "interrupted")

    def test_an_old_completed_job_is_never_removed_by_the_server(self) -> None:
        store = main.JOB_STORE
        store.create_job(job_request("old-job"))
        store.set_status("old-job", "completed", JobProgress(total_photos=1))
        status_path = store.job_dir("old-job") / "status.json"
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        payload["updated_at"] = payload["completed_at"] = "2020-01-01T00:00:00+00:00"
        status_path.write_text(json.dumps(payload), encoding="utf-8")

        def contents() -> dict[str, bytes]:
            directory = store.job_dir("old-job")
            return {
                path.relative_to(directory).as_posix(): path.read_bytes()
                for path in directory.rglob("*")
                if path.is_file()
            }

        before = contents()
        threads_before = set(threading.enumerate())

        with TestClient(main.app):
            pass
        store.create_job(job_request("new-job"))
        store.save_preview_bytes("new-job", "photo-1", JPEG)
        # The server's own runner settings, over the temporary store.
        runner = JobRunner(store, 1, logging.getLogger("test-job-runner"))
        with (
            patch("server.job_runner.generate_metadata_for_image", return_value=METADATA),
            patch(
                "server.job_runner.review_agency_assignments",
                side_effect=lambda **kwargs: kwargs["results"],
            ),
        ):
            runner.process("new-job")
        runner.executor.shutdown(wait=True)
        for thread in set(threading.enumerate()) - threads_before:
            thread.join(10)

        self.assertEqual(store.get_status("new-job")["status"], "completed")
        self.assertEqual(contents(), before)

    def test_a_job_removed_from_outside_is_unknown(self) -> None:
        store = main.JOB_STORE
        store.create_job(job_request("removed-job"))
        store.set_status("removed-job", "completed", JobProgress(total_photos=1))
        with TestClient(main.app) as client:
            self.assertEqual(
                client.get("/jobs/removed-job/status").status_code, 200
            )
            shutil.rmtree(store.job_dir("removed-job"))
            for response in (
                client.get("/jobs/removed-job/status"),
                client.get("/jobs/removed-job/result"),
                client.delete("/jobs/removed-job"),
            ):
                with self.subTest(request=str(response.request.url)):
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.json()["detail"], "Unknown job")

    def test_job_containing_context_is_rejected(self) -> None:
        payload = job_request("context-job").model_dump(mode="json")
        payload["photos"][0]["context"] = {}
        with TestClient(main.app) as client:
            response = client.post("/jobs", json=payload)
        self.assertEqual(response.status_code, 422)
        self.assertFalse(main.JOB_STORE.exists("context-job"))

    def test_synchronous_endpoints_are_removed(self) -> None:
        with TestClient(main.app) as client:
            for route in ("/generate-metadata", "/generate-metadata-json"):
                with self.subTest(route=route):
                    self.assertEqual(client.post(route, json={}).status_code, 404)


class ContractDefaultTests(unittest.TestCase):
    def test_default_plugin_version_matches_plugin(self) -> None:
        self.assertEqual(job_request().plugin_version, "1.5.0")

    def test_runner_passes_only_preview_and_filename_to_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runner = JobRunner(store, 1, logging.getLogger("test-job-runner"))
            job_id, _ = store.create_job(job_request())
            with (
                patch(
                    "server.job_runner.generate_metadata_for_image",
                    return_value=METADATA,
                ) as generate,
                patch(
                    "server.job_runner.review_agency_assignments",
                    side_effect=lambda **kwargs: kwargs["results"],
                ),
            ):
                runner.process(job_id)
            runner.executor.shutdown(wait=True)
            generate.assert_called_once()
            self.assertEqual(
                generate.call_args.args,
                (str(store.preview_path(job_id, "photo-1")), "one.jpg"),
            )
            self.assertEqual(list(generate.call_args.kwargs), ["diagnostics"])

    def test_existing_yaml_with_upload_dir_still_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.yaml"
            config_path.write_text(
                'server:\n  port: 8123\n  upload_dir: "_uploads"\n', encoding="utf-8"
            )
            env = {**os.environ, "LR_METADATA_CONFIG": str(config_path)}
            completed = subprocess.run(
                [sys.executable, "-c", "import server.config as c; print(c.PORT)"],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr[-800:])
        self.assertEqual(completed.stdout.strip(), "8123")

    def test_yaml_with_the_retired_retention_setting_still_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.yaml"
            config_path.write_text(
                "server:\n  port: 8123\n  job_retention_days: 3\n", encoding="utf-8"
            )
            env = {**os.environ, "LR_METADATA_CONFIG": str(config_path)}
            completed = subprocess.run(
                [sys.executable, "-c", "import server.config as c; print(c.PORT)"],
                cwd=str(Path(__file__).resolve().parents[1]),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr[-800:])
        self.assertEqual(completed.stdout.strip(), "8123")


class LightroomAsyncContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        plugin = Path(__file__).resolve().parent.parent / "lightroom-plugin" / "LRStockMetadata.lrplugin"
        cls.submit_source = (plugin / "GenerateStockMetadata.lua").read_text(encoding="utf-8")
        cls.check_source = (plugin / "CheckJobStatus.lua").read_text(encoding="utf-8")
        cls.client_source = (plugin / "JobClient.lua").read_text(encoding="utf-8")
        cls.info_source = (plugin / "Info.lua").read_text(encoding="utf-8")

    def test_metadata_reads_allow_yielding_and_use_the_right_keys(self) -> None:
        for source in (self.submit_source, self.check_source):
            self.assertNotRegex(source, r"(?<!LrTasks\.)\bpcall\(function\(\) return (photo|catalog):")
        self.assertIn('readFormatted(photo, "title")', self.submit_source)
        self.assertIn('readFormatted(photo, "caption")', self.submit_source)
        self.assertIn('readRaw(photo, "keywords")', self.submit_source)
        self.assertIn('readRaw(photo, "gps")', self.submit_source)
        self.assertIn('getMeta(photo, "uuid")', self.submit_source)
        self.assertIn('local photoId = "photo-" .. tostring(photo.localIdentifier or index)', self.submit_source)
        self.assertIn("LrTasks.pcall(function() return catalog:findPhotoByUuid", self.check_source)
        self.assertIn("wantedByLocalId", self.check_source)

    def test_skip_existing_reads_only_when_not_overwriting_and_stops_on_error(self) -> None:
        self.assertEqual(self.submit_source.count("hasCompleteMetadata(photo)"), 2)
        self.assertIn("if not overwrite then\n            complete = hasCompleteMetadata(photo)", self.submit_source)
        self.assertIn('readFormatted(photo, "instructions")', self.submit_source)
        self.assertIn(
            "if not (titleOk and captionOk and keywordsOk and instructionsOk) then return nil end",
            self.submit_source,
        )
        self.assertIn("Could not read existing metadata.", self.submit_source)
        self.assertIn('"Overwrite",\n        "Cancel",\n        "Skip Existing"\n    )', self.submit_source)
        self.assertIn('if choice ~= "ok" and choice ~= "other" then return end', self.submit_source)

    def test_skip_existing_requires_all_four_fields(self) -> None:
        self.assertIn(
            "return not isBlank(title)\n"
            "        and not isBlank(caption)\n"
            "        and #(keywords or {}) > 0\n"
            "        and isAgencyTag(instructions)\nend",
            self.submit_source,
        )

    def test_only_the_four_agency_tags_count_as_routing(self) -> None:
        table = self.submit_source.split("local AGENCY_TAGS = {", 1)[1].split("}", 1)[0]
        self.assertEqual(
            sorted(re.findall(r'\["([^"]*)"\] = true', table)),
            [
                "agency:adobe_shutterstock",
                "agency:getty_commercial",
                "agency:getty_editorial",
                "agency:shutterstock_editorial",
            ],
        )
        self.assertIn(
            'AGENCY_TAGS[tostring(value or ""):match("^%s*(.-)%s*$")] == true',
            self.submit_source,
        )

    def test_gps_check_precedes_job_folder_and_export(self) -> None:
        check = self.submit_source.index("showMissingGpsDialog(missingGps)")
        self.assertLess(check, self.submit_source.index("JobState.createFolder("))
        self.assertLess(check, self.submit_source.index("exportPreviews(exportPhotos"))
        self.assertIn("MAX_LISTED_PHOTOS_WITHOUT_GPS = 20", self.submit_source)
        self.assertIn("Fill Missing Location Metadata", self.submit_source)
        self.assertIn("Nothing was exported or submitted.", self.submit_source)

    def test_plugin_sends_no_context_and_reports_new_version(self) -> None:
        self.assertNotIn("context", self.submit_source.lower())
        self.assertIn('plugin_version = "1.5.0"', self.submit_source)
        self.assertIn("major = 1, minor = 5, revision = 0", self.info_source)

    def test_submit_returns_after_queue_acknowledgement(self) -> None:
        self.assertIn("JobClient.submit", self.submit_source)
        self.assertNotIn("/generate-metadata-json", self.submit_source)
        self.assertNotIn("setRawMetadata", self.submit_source)

    def test_filename_fallback_and_saved_manifest_repair_are_present(self) -> None:
        self.assertIn("local function photoFilename", self.submit_source)
        self.assertIn('getFormattedMeta(photo, "fileName")', self.submit_source)
        self.assertIn("LrPathUtils.leafName(originalPath)", self.submit_source)
        self.assertIn("repairManifestFilenames", self.check_source)
        self.assertIn("serverPhoto.original_filename = filename", self.check_source)

    def test_status_command_supports_resume_and_cached_results(self) -> None:
        self.assertIn('active.status == "submitting"', self.check_source)
        self.assertIn("JobClient.run", self.check_source)
        self.assertIn('active.status == "downloaded"', self.check_source)
        self.assertIn("completed_result.json", self.check_source)
        self.assertIn("Delete Job", self.check_source)
        self.assertIn("JobClient.delete", self.check_source)

    def test_a_missing_job_offers_clear_job(self) -> None:
        missing = self.check_source.split('match("HTTP error 404") then', 1)[1]
        missing = missing.split("Stock metadata status error", 1)[0]
        self.assertIn('"Clear Job",\n                    "Keep Job"', missing)
        self.assertIn(
            'if clear == "ok" then\n'
            "                    local cleared, clearError = JobState.deleteActive(jobRoot)",
            missing,
        )
        self.assertIn("It may have been removed by a cleanup.", missing)

    def test_failed_job_dialog_caps_the_error_list(self) -> None:
        self.assertIn("local MAX_LISTED_ERRORS = 20", self.check_source)
        self.assertIn('"and " .. tostring(#errors - MAX_LISTED_ERRORS) .. " more"', self.check_source)
        self.assertIn("summarizeErrors(status.errors or {})", self.check_source)
        self.assertIn('"Resume Job",\n                "More Options"', self.check_source)

    def test_result_apply_batches_catalog_writes_and_reuses_keywords(self) -> None:
        self.assertIn("local APPLY_BATCH_SIZE = 25", self.check_source)
        self.assertIn("for batchStart = 1, total, APPLY_BATCH_SIZE do", self.check_source)
        self.assertIn("local keywordByName = {}", self.check_source)
        self.assertIn("local keyword = keywordByName[keywordName]", self.check_source)
        self.assertIn("keywordByName[keywordName] = keyword", self.check_source)
        self.assertIn("LrTasks.yield()", self.check_source)

    def test_status_menu_and_timeout_contract_are_present(self) -> None:
        self.assertIn("Check Job Status / Apply Results", self.info_source)
        self.assertIn('"POST",\n        settings.timeoutSeconds', self.client_source)

    def test_plugin_uses_one_export_session_and_binary_job_uploads(self) -> None:
        self.assertEqual(self.submit_source.count("LrExportSession {"), 1)
        self.assertIn("photosToExport = photos", self.submit_source)
        self.assertIn("LR_initialSequenceNumber = 1", self.submit_source)
        self.assertIn("preview/binary", self.client_source)
        self.assertNotIn("base64Encode", self.client_source)


if __name__ == "__main__":
    unittest.main()

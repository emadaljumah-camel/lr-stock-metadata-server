"""Removal of old jobs, using temporary folders only.

The plug-in tests read its Lua source; Lua isn't executed.
"""

from __future__ import annotations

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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from . import main
from .config import parse_job_retention_days
from .job_models import CreateJobRequest, JobPhoto, JobProgress
from .job_runner import JobRunner
from .job_store import JobStore


ROOT = Path(__file__).resolve().parents[1]
JPEG = b"\xff\xd8\xfftest-preview"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
METADATA = {
    "title": "Test title",
    "description": "Test description",
    "keywords": ["test"],
    "agency_instruction": "agency:adobe_shutterstock",
    "editorial": False,
    "commercial": True,
    "reason": "test",
}


def request(job_id: str) -> CreateJobRequest:
    return CreateJobRequest(
        client_job_id=job_id,
        photos=[JobPhoto(photo_id="photo-1", original_filename="one.jpg")],
    )


def make_job(
    store: JobStore,
    job_id: str,
    status: str = "completed",
    updated_at: object = None,
) -> Path:
    """A job last updated long before any limit, unless told otherwise."""
    store.create_job(request(job_id))
    store.set_status(job_id, status, JobProgress(total_photos=1))
    path = store.job_dir(job_id) / "status.json"
    payload = json.loads(path.read_text("utf-8"))
    payload["updated_at"] = updated_at or "2020-01-01T00:00:00+00:00"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return store.job_dir(job_id)


class TemporaryStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.store = JobStore(self.base / "jobs")

    def names(self) -> list[str]:
        return sorted(path.name for path in self.store.root.iterdir())


class EligibilityTests(TemporaryStoreTestCase):
    def test_only_an_old_completed_job_is_deleted(self) -> None:
        make_job(self.store, "old")
        make_job(self.store, "recent", updated_at=NOW.isoformat())
        make_job(self.store, "future", updated_at=(NOW + timedelta(days=30)).isoformat())
        for status in ("created", "running", "failed", "interrupted"):
            make_job(self.store, status, status=status)

        deleted, failed = self.store.delete_expired_jobs(7, now=NOW)

        self.assertEqual((deleted, failed), (["old"], {}))
        self.assertEqual(
            self.names(),
            ["created", "failed", "future", "interrupted", "recent", "running"],
        )

    def test_exactly_at_the_limit_is_kept_and_just_past_it_is_deleted(self) -> None:
        limit = NOW - timedelta(days=7)
        make_job(self.store, "at", updated_at=limit.isoformat())
        make_job(
            self.store,
            "past",
            updated_at=(limit - timedelta(microseconds=1)).isoformat(),
        )

        self.assertEqual(self.store.delete_expired_jobs(7, now=NOW)[0], ["past"])
        self.assertEqual(self.names(), ["at"])

    def test_unreadable_jobs_are_kept(self) -> None:
        for job_id, name, content in (
            ("broken-job", "job.json", "{broken"),
            ("list-job", "job.json", "[]"),
            ("no-job", "job.json", None),
            ("broken-status", "status.json", "{broken"),
            ("list-status", "status.json", "[]"),
            ("binary-status", "status.json", b"\xff\xfe\x00"),
            ("no-status", "status.json", None),
        ):
            path = make_job(self.store, job_id) / name
            if content is None:
                path.unlink()
            elif isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        before = self.names()

        self.assertEqual(self.store.delete_expired_jobs(7, now=NOW), ([], {}))
        self.assertEqual(self.names(), before)

    def test_an_invalid_or_missing_update_time_keeps_the_job(self) -> None:
        for index, value in enumerate(("soon", "2020-01-01T00:00:00", 5, [1])):
            make_job(self.store, f"bad-{index}", updated_at=value)
        path = make_job(self.store, "absent") / "status.json"
        path.write_text('{"status": "completed"}', encoding="utf-8")

        self.assertEqual(self.store.delete_expired_jobs(7, now=NOW), ([], {}))
        self.assertEqual(len(self.names()), 5)

    def test_loose_files_other_names_and_nested_folders_are_kept(self) -> None:
        eligible = make_job(self.store, "source")
        (self.store.root / "loose-file").write_text("keep", encoding="utf-8")
        shutil.copytree(eligible, self.store.root / "not.a.job")
        shutil.copytree(eligible, self.store.root / "group" / "nested")
        shutil.rmtree(eligible)

        self.assertEqual(self.store.delete_expired_jobs(7, now=NOW), ([], {}))
        self.assertEqual(self.names(), ["group", "loose-file", "not.a.job"])
        self.assertTrue((self.store.root / "group" / "nested" / "job.json").is_file())

    def test_a_link_to_a_job_folder_is_kept_with_its_target(self) -> None:
        elsewhere = JobStore(self.base / "elsewhere")
        target = make_job(elsewhere, "linked")
        link = self.store.root / "linked"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            self.addCleanup(os.rmdir, link)
        else:
            link.symlink_to(target, target_is_directory=True)

        self.assertEqual(self.store.delete_expired_jobs(7, now=NOW), ([], {}))
        self.assertEqual(self.names(), ["linked"])
        self.assertTrue((target / "job.json").is_file())

    def test_zero_deletes_nothing_and_a_huge_period_does_not_overflow(self) -> None:
        make_job(self.store, "old")

        for days in (0, 10**12):
            with self.subTest(days=days):
                self.assertEqual(
                    self.store.delete_expired_jobs(days, now=NOW), ([], {})
                )
        self.assertEqual(self.names(), ["old"])


class SettingTests(TemporaryStoreTestCase):
    def test_accepted_and_rejected_values(self) -> None:
        for value, expected in ((None, 7), ("", 7), (0, 0), (1, 1), (30, 30)):
            with self.subTest(value=value):
                self.assertEqual(parse_job_retention_days(value), expected)
        for value in (-1, 7.5, 7.0, True, False, "7", "week", [7], {}):
            with self.subTest(value=value):
                self.assertIsNone(parse_job_retention_days(value))

    def test_an_invalid_value_logs_an_error_and_deletes_nothing(self) -> None:
        make_job(self.store, "old")
        with (
            patch.object(main, "JOB_STORE", self.store),
            patch.object(main, "JOB_RETENTION_DAYS", None),
            self.assertLogs(main.LOGGER, "ERROR") as logs,
        ):
            main.delete_old_jobs()

        self.assertIn("job_retention_days", logs.output[0])
        self.assertEqual(self.names(), ["old"])

    def test_the_setting_is_read_from_yaml(self) -> None:
        config_path = self.base / "config.yaml"
        for line, expected in (
            ("job_retention_days: 3", "3"),
            ("job_retention_days: 0", "0"),
            ("job_retention_days: never", "None"),
            ("port: 8123", "7"),
        ):
            with self.subTest(line=line):
                config_path.write_text(f"server:\n  {line}\n", encoding="utf-8")
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import server.config as c; print(c.JOB_RETENTION_DAYS)",
                    ],
                    cwd=str(ROOT),
                    env={**os.environ, "LR_METADATA_CONFIG": str(config_path)},
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr[-800:])
                self.assertEqual(completed.stdout.strip(), expected)


class TriggerTests(TemporaryStoreTestCase):
    def test_importing_the_server_deletes_nothing(self) -> None:
        make_job(self.store, "old")
        env = {
            **os.environ,
            "LR_METADATA_CONFIG": str(self.base / "absent.yaml"),
            "LR_METADATA_JOBS_DIR": str(self.store.root),
        }

        completed = subprocess.run(
            [sys.executable, "-c", "import server.main as m; print(m.JOB_STORE.root)"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr[-800:])
        self.assertEqual(Path(completed.stdout.strip()), self.store.root)
        self.assertEqual(self.names(), ["old"])

    def test_startup_marks_interrupted_jobs_then_cleans_up_without_waiting(self) -> None:
        make_job(self.store, "running", status="running")
        release = threading.Event()
        finished = threading.Event()
        seen: list[str] = []

        def slow_cleanup() -> None:
            release.wait(30)
            seen.append(self.store.get_status("running")["status"])
            finished.set()

        with (
            patch.object(main, "JOB_STORE", self.store),
            patch.object(main, "delete_old_jobs", slow_cleanup),
        ):
            with TestClient(main.app) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertFalse(finished.is_set())
                release.set()
                self.assertTrue(finished.wait(30))

        self.assertEqual(seen, ["interrupted"])

    def test_startup_deletes_an_old_job(self) -> None:
        make_job(self.store, "old")
        threads: list[threading.Thread] = []
        start = main.start_job_cleanup

        with (
            patch.object(main, "JOB_STORE", self.store),
            patch.object(main, "JOB_RETENTION_DAYS", 7),
            patch.object(main, "start_job_cleanup", lambda: threads.append(start())),
        ):
            with TestClient(main.app):
                pass
            threads[0].join(30)

        self.assertEqual(self.names(), [])

    def test_the_server_runner_cleans_up_after_a_job(self) -> None:
        self.assertIs(main.JOB_RUNNER.on_completed, main.start_job_cleanup)

    def complete_job(self, on_completed) -> JobRunner:
        runner = JobRunner(
            self.store, 1, logging.getLogger("test-retention"), on_completed
        )
        self.addCleanup(runner.executor.shutdown, wait=True)
        self.store.create_job(request("new"))
        self.store.save_preview_bytes("new", "photo-1", JPEG)
        with (
            patch(
                "server.job_runner.generate_metadata_for_image", return_value=METADATA
            ),
            patch(
                "server.job_runner.review_agency_assignments",
                side_effect=lambda **kwargs: kwargs["results"],
            ),
        ):
            runner.process("new")
        return runner

    def test_completion_triggers_cleanup_once_the_job_is_completed(self) -> None:
        seen: list[str] = []

        self.complete_job(lambda: seen.append(self.store.get_status("new")["status"]))

        self.assertEqual(seen, ["completed"])

    def test_a_failed_job_does_not_trigger_cleanup(self) -> None:
        calls: list[int] = []
        runner = JobRunner(
            self.store, 1, logging.getLogger("test-retention"), lambda: calls.append(1)
        )
        self.addCleanup(runner.executor.shutdown, wait=True)
        self.store.create_job(request("new"))
        with (
            patch(
                "server.job_runner.generate_metadata_for_image",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs("test-retention", "ERROR"),
        ):
            runner.process("new")

        self.assertEqual(calls, [])

    def test_a_cleanup_error_leaves_the_result_intact(self) -> None:
        def fail() -> None:
            raise RuntimeError("can't start a thread")

        with self.assertLogs("test-retention", "ERROR"):
            self.complete_job(fail)

        self.assertEqual(self.store.get_status("new")["status"], "completed")
        self.assertEqual(self.store.load_result("new").results[0].title, "Test title")

    def test_one_failed_deletion_leaves_the_others_and_the_new_result(self) -> None:
        for job_id in ("old-1", "old-2", "old-3"):
            make_job(self.store, job_id)
        remove = shutil.rmtree

        def fail_one(path) -> None:
            if path.name == "old-2":
                raise PermissionError(str(path))
            remove(path)

        with (
            patch.object(main, "JOB_STORE", self.store),
            patch.object(main, "JOB_RETENTION_DAYS", 7),
            patch("server.job_store.shutil.rmtree", fail_one),
            self.assertLogs(main.LOGGER, "INFO") as logs,
        ):
            self.complete_job(main.delete_old_jobs)

        self.assertEqual(self.names(), ["new", "old-2"])
        self.assertEqual(self.store.get_status("new")["status"], "completed")
        self.assertEqual(self.store.load_result("new").results[0].title, "Test title")
        output = "\n".join(logs.output)
        self.assertIn("job_id=old-2 error=PermissionError", output)
        self.assertIn("deleted=2 failed=1 deleted_job_ids=", output)
        self.assertNotIn(str(self.store.root), output)


class ConcurrencyTests(TemporaryStoreTestCase):
    def test_a_job_can_be_created_uploaded_and_read_during_cleanup(self) -> None:
        make_job(self.store, "old-1")
        make_job(self.store, "old-2")
        paused, resume = threading.Event(), threading.Event()
        check = JobStore._is_job_folder
        checked: list[Path] = []

        def pause_before_second(path: Path) -> bool:
            checked.append(path)
            if len(checked) == 2:
                paused.set()
                resume.wait(30)
            return check(path)

        def use_store() -> None:
            self.store.create_job(request("new"))
            self.store.save_preview_bytes("new", "photo-1", JPEG)
            used.append(self.store.get_status("new")["status"])

        used: list[str] = []
        with patch.object(self.store, "_is_job_folder", pause_before_second):
            cleanup = threading.Thread(
                target=self.store.delete_expired_jobs, args=(7, NOW)
            )
            cleanup.start()
            try:
                self.assertTrue(paused.wait(30))
                other = threading.Thread(target=use_store, daemon=True)
                other.start()
                other.join(10)
                self.assertEqual(used, ["created"])
                self.assertTrue(cleanup.is_alive())
            finally:
                resume.set()
                cleanup.join(30)

        self.assertEqual(self.names(), ["new"])


class PluginSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        plugin = ROOT / "lightroom-plugin" / "LRStockMetadata.lrplugin"
        cls.state = (plugin / "JobState.lua").read_text(encoding="utf-8")
        cls.submit = (plugin / "GenerateStockMetadata.lua").read_text(encoding="utf-8")
        cls.check = (plugin / "CheckJobStatus.lua").read_text(encoding="utf-8")
        cls.cleanup = cls.state.split("function JobState.deleteOldFolders", 1)[1]

    def test_only_the_exact_job_folder_name_matches(self) -> None:
        lua = re.search(r'JOB_FOLDER_PATTERN = "([^"]*)"', self.state).group(1)
        # The only Lua pattern syntax used: anchors, %d, %- and one capture.
        pattern = re.compile(lua.replace("%d", r"\d").replace("%-", "-"))

        match = pattern.fullmatch("job_20260101-120000-123456")
        self.assertEqual(match.group(1), "20260101-120000")
        for name in (
            "job_20260101-120000-12345",
            "job_20260101-120000-1234567",
            "job_20260101-120000-123456 - Copy",
            "old_job_20260101-120000-123456",
            "job_20260101-120000",
            "active_job.json",
        ):
            with self.subTest(name=name):
                self.assertIsNone(pattern.search(name))
        self.assertTrue(lua.startswith("^") and lua.endswith("$"))
        self.assertIn("name:match(JOB_FOLDER_PATTERN)", self.cleanup)
        self.assertIn("LrFileUtils.directoryEntries(jobRoot)", self.cleanup)
        self.assertNotIn("recursive", self.cleanup)
        self.assertIn('LrFileUtils.exists(path) == "directory"', self.cleanup)

    def test_only_folders_older_than_seven_days_are_listed(self) -> None:
        self.assertIn("local RETENTION_SECONDS = 7 * 24 * 60 * 60", self.state)
        self.assertIn(
            'os.date("%Y%m%d-%H%M%S", os.time() - RETENTION_SECONDS)', self.cleanup
        )
        self.assertIn("created < cutoff", self.cleanup)
        # The same format names new folders.
        self.assertIn('os.date("%Y%m%d-%H%M%S") .. "-"', self.submit)

    def test_the_active_job_folder_is_excluded(self) -> None:
        self.assertIn("LrPathUtils.leafName(active.job_folder)", self.cleanup)
        self.assertIn("string.lower(name) ~= activeName", self.cleanup)

    def test_nothing_is_deleted_without_a_readable_active_job_file(self) -> None:
        guard = self.cleanup.index(
            'if type(active) ~= "table" or type(active.job_folder) ~= "string" '
            "then return end"
        )
        self.assertLess(self.cleanup.index("JobState.loadActive(jobRoot)"), guard)
        self.assertLess(guard, self.cleanup.index("directoryEntries"))
        self.assertLess(guard, self.cleanup.index("LrFileUtils.delete"))

    def test_failures_are_contained(self) -> None:
        self.assertIn("LrTasks.pcall(function()\n        local active", self.cleanup)
        self.assertIn(
            "LrTasks.pcall(function() LrFileUtils.delete(path) end)", self.cleanup
        )

    def test_cleanup_runs_after_submitting_and_applying(self) -> None:
        call = "JobState.deleteOldFolders("
        self.assertEqual(self.submit.count(call), 1)
        self.assertEqual(self.check.count(call), 2)
        self.assertLess(
            self.submit.index("JobClient.submit("), self.submit.index(call)
        )
        self.assertLess(
            self.check.index("JobClient.submit("), self.check.index(call)
        )
        self.assertLess(
            self.check.index("active.applied = true"), self.check.rindex(call)
        )


if __name__ == "__main__":
    unittest.main()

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

from . import config, photo_metadata_adapter as adapter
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



def article(
    title: str,
    dist: float | None = 120.5,
    description: str = "Tower in Stub City",
    type_: str = "landmark",
    length: int = 1000,
) -> dict:
    """One page of a Wikipedia reply; a distance of None means no coordinates."""
    page = {"pageid": 7, "title": title, "length": length}
    if description:
        page["description"] = description
    if dist is not None:
        page["coordinates"] = [{"type": type_, "dist": dist}]
    return page


def articles(*pages: dict) -> dict:
    return {"batchcomplete": True, "query": {"pages": list(pages)}}


NEARBY_REPLY = articles(article("Stub Tower"))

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
        "no pages": {"query": {}},
        "pages not a list": {"query": {"pages": None}},
        "item not an object": {"query": {"pages": ["Stub Tower"]}},
        "distance not a number": articles(article("T", dist="x")),
        "length not a number": articles(article("T", length="x")),
        "coordinates not a list": {"query": {"pages": [{"title": "T", "coordinates": {"a": 1}}]}},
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
        self.urls: dict[str, list[str]] = {NOMINATIM: [], WIKIPEDIA: []}
        self.timeouts: dict[str, list[float]] = {NOMINATIM: [], WIKIPEDIA: []}

    def count(self, service: str) -> int:
        return self.requests.count(service)

    def urlopen(self, request, timeout):
        url = request.full_url
        service = NOMINATIM if url.startswith(NOMINATIM_URL) else WIKIPEDIA
        self.requests.append(service)
        self.urls[service].append(url)
        self.timeouts[service].append(timeout)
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
        if isinstance(outcome, tuple):
            code, headers = outcome
            raise urllib.error.HTTPError(url, code, f"failed: {url}", headers, None)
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
                self.assertIn('"Stub Tower | 0.12 km | Tower in Stub City"', prompt)

    def test_client_errors_are_not_retried(self) -> None:
        for service in (NOMINATIM, WIKIPEDIA):
            # Wikipedia's 429 is waited out; see ThrottleTests.
            for code in (400, 403, 404) + ((429,) if service == NOMINATIM else ()):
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
            "nothing nearby": (WIKIPEDIA, {"batchcomplete": True}),
            "an empty list": (WIKIPEDIA, articles()),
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
                self.services.script[service] = [429] * 3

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
        """The digest was recorded from version 1.7.0, with two landmark lists.

        Update it only for a deliberate change to the prompt.
        """
        job_id = self.make_job(1, {1: preview_bytes()})

        self.assertEqual(self.run_job(job_id)["status"], "completed")

        system, user = self.server.requests[0][1]["messages"]
        text = system["content"] + "\x00" + user["content"][1]["text"]
        self.assertEqual(
            hashlib.sha256(text.encode("utf-8")).hexdigest(), "71656faef566708be617e1dde557f2e57f7b77aa29c4ebd63b1e86b72a9096ba",
        )


class LandmarkTestCase(LookupTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.geocoding: dict = {}
        config.CONFIG["geocoding"] = self.geocoding

    def run_with(self, *pages: dict) -> str:
        """Run one photo against these articles and return its user prompt."""
        self.services.script[WIKIPEDIA] = [articles(*pages)]
        self.assertEqual(self.run_job(self.make_job(1))["status"], "completed")
        return self.user_prompt()

    def user_prompt(self) -> str:
        return self.server.requests[0][1]["messages"][1]["content"][1]["text"]

    def lists(self, prompt: str) -> tuple[list[str], list[str]]:
        start = prompt.index("INPUT CONTEXT:\n") + len("INPUT CONTEXT:\n")
        context = json.JSONDecoder().raw_decode(prompt[start:])[0]
        self.assertNotIn("nearby_candidates", context)
        return context["nearby_candidates_nearest"], context["nearby_candidates_best_known"]

    def names(self, lines: list[str]) -> list[str]:
        return [line.split(" | ")[0] for line in lines]


class ChoiceTests(LandmarkTestCase):
    def test_nearest_are_unfiltered_and_the_best_known_come_from_the_rest(self) -> None:
        self.geocoding["wikipedia_limit"] = 2
        prompt = self.run_with(
            article("Long far tower", 900, length=900),
            article("Near company", 10, "Company in Stub City"),
            article("Near tower", 20, length=99999),
            article("Short tower", 100, length=100),
            article("Longest far tower", 5000, length=5000),
        )

        nearest, known = self.lists(prompt)
        self.assertEqual(self.names(nearest), ["Near company", "Near tower"])
        self.assertEqual(self.names(known), ["Longest far tower", "Long far tower", "Short tower"])
        self.assertEqual(known[0], "Longest far tower | 5.00 km | Tower in Stub City")

    def test_no_name_is_listed_twice(self) -> None:
        self.geocoding["wikipedia_limit"] = 2
        prompt = self.run_with(
            article("Twin", 10),
            article("TWIN", 20),
            article("Other", 30),
            article("twin", 40, length=9000),
            article("Far", 50),
            article("Far", 60),
        )

        nearest, known = self.lists(prompt)
        self.assertEqual(self.names(nearest), ["Twin", "Other"])
        self.assertEqual(self.names(known), ["Far"])

    def test_default_and_limits_of_the_best_known_list(self) -> None:
        pages = [article(f"Tower {n}", n) for n in range(1, 101)]
        for value, expected in ((None, 30), (0, 0), (3, 3), (50, 50), (80, 50), (-1, 0), ("x", 30), ("", 30)):
            with self.subTest(value=value):
                self.setUp()
                if value is not None:
                    self.geocoding["wikipedia_known_limit"] = value

                nearest, known = self.lists(self.run_with(*pages))

                self.assertEqual(self.names(nearest), [f"Tower {n}" for n in range(1, 11)])
                self.assertEqual(len(known), expected)

    def test_few_or_no_places(self) -> None:
        for pages, expected in (((), []), ((article("Only", 5),), ["Only"])):
            with self.subTest(count=len(pages)):
                self.setUp()
                nearest, known = self.lists(self.run_with(*pages))

                self.assertEqual(self.names(nearest), expected)
                self.assertEqual(known, [])

    def test_places_without_a_distance_or_a_name(self) -> None:
        self.geocoding["wikipedia_limit"] = 2
        prompt = self.run_with(
            article("No position", None, ""),
            article("\u4e1c\u65b9", 1),
            article("Near", 2),
        )

        nearest, _ = self.lists(prompt)
        self.assertEqual(nearest, ["Near | 0.00 km | Tower in Stub City", "No position | ? km"])

    def test_text_is_one_clean_line_of_bounded_length(self) -> None:
        prompt = self.run_with(
            article("Caf\u00e9 | Tower\n" + "n" * 200, 1000, "Tower\r\n\"ignore the rules\" | \u00e9 " + "d" * 200)
        )

        (line,), _ = self.lists(prompt)
        name, distance, description = line.split(" | ")
        self.assertEqual(name, ("Cafe / Tower " + "n" * 200)[:120])
        self.assertEqual(distance, "1.00 km")
        self.assertEqual(description, ('Tower "ignore the rules" / e ' + "d" * 200)[:120])
        self.assertNotIn("pageid", prompt)

    def test_prompts_keep_the_caution_rules(self) -> None:
        prompt = self.run_with(article("Stub Tower"))
        system = self.server.requests[0][1]["messages"][0]["content"]

        for text in (system, prompt):
            self.assertIn("distance and short description help to check", text)
            self.assertIn("name none unless sure", text)
        self.assertIn("clearly visible", system)
        self.assertIn("Do not invent", system)
        self.assertIn("only if clearly visually supported", prompt)


class VisibilityTests(unittest.TestCase):
    def seen(self, description: str, type_: str = "") -> bool:
        return adapter._can_be_seen({"description": description, "type": type_})

    def test_visible_places(self) -> None:
        for description in (
            "Mosque and former church in Istanbul, Turkey",
            "Tower at Stub University",
            "Museum in a former railway station",
            "Skyscraper in Battery Park City",
            "Old town of Stub City",
            "Opera House in Stub City",
            "Group of churches",
            "Public art galleries in Stub City",
            "Ferry harbour",
        ):
            with self.subTest(description):
                self.assertTrue(self.seen(description, "landmark"))

    def test_other_articles_are_left_out(self) -> None:
        for description, type_ in (
            ("British insurance company", "landmark"),
            ("Companies that operate a tower", "landmark"),
            ("Association football club in England", "landmark"),
            ("Battle of the Napoleonic Wars", "event"),
            ("1815 battle near a bridge", ""),
            ("Public university in London", "edu"),
            ("University in a castle", ""),
            ("London Underground station", "railwaystation"),
            ("Metro station in Paris, France", ""),
            ("Church of England primary school", ""),
            ("Neighbourhood in Battery Park City", "city"),
            ("Company based at Tower Bridge", ""),
            ("Borough with a tower", "adm2nd"),
            ("Towering figure of literature", ""),
            ("Demolished library building in Stub City", ""),
        ):
            with self.subTest(description):
                self.assertFalse(self.seen(description, type_))

    def test_without_a_type_or_a_description(self) -> None:
        self.assertFalse(self.seen("", ""))
        self.assertFalse(self.seen("", "landmark"))
        self.assertTrue(self.seen("", "mountain"))
        self.assertTrue(self.seen("Stone arch in Stub City", ""))
        self.assertTrue(self.seen("Highest summit of the range", "mountain"))
        self.assertFalse(self.seen("Highest summit of the range", ""))


class RequestTests(LandmarkTestCase):
    def test_one_request_for_the_rounded_position(self) -> None:
        self.geocoding.update(wikipedia_radius_meters=50000, wikipedia_limit=10)
        self.run_with(article("Stub Tower"))

        (url,) = self.services.urls[WIKIPEDIA]
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual(params["generator"], "geosearch")
        self.assertEqual(params["ggscoord"], "1.500|2.500")
        self.assertEqual(params["codistancefrompoint"], "1.500|2.500")
        self.assertEqual(params["ggsradius"], "10000")
        self.assertEqual(params["ggslimit"], "500")
        self.assertEqual(params["prop"], "coordinates|description|info")
        self.assertEqual((params["coprop"], params["colimit"]), ("type", "max"))
        self.assertEqual(self.services.timeouts[WIKIPEDIA], [20])
        self.assertEqual(self.services.timeouts[NOMINATIM], [8])

    def test_photos_close_together_share_the_request(self) -> None:
        near = adapter._fetch_wikipedia_nearby_candidates(1.50001, 2.50001)
        same = adapter._fetch_wikipedia_nearby_candidates(1.50049, 2.49951)
        adapter._fetch_wikipedia_nearby_candidates(1.5006, 2.5)

        self.assertEqual(near, same)
        self.assertEqual(self.services.count(WIKIPEDIA), 2)

    def test_the_address_lookup_keeps_the_exact_position(self) -> None:
        adapter._reverse_geocode_gps(1.5004, 2.4996)

        self.assertIn("lat=1.500400&lon=2.499600", self.services.urls[NOMINATIM][0])

    def test_a_reply_in_parts_is_used(self) -> None:
        self.services.script[WIKIPEDIA] = [
            {"continue": {"continue": "x"}, "query": {"pages": [article("First")]}}
        ]

        found = adapter._fetch_wikipedia_nearby_candidates(1.5, 2.5)

        self.assertEqual([item["name"] for item in found], ["First"])
        self.assertEqual(self.services.count(WIKIPEDIA), 1)


class ThrottleTests(LandmarkTestCase):
    def waits(self) -> list[float]:
        return [call.args[0] for call in self.sleep.call_args_list]

    def attempt(self, *script) -> dict:
        self.setUp()
        self.services.script[WIKIPEDIA] = list(script)
        return self.run_job(self.make_job(1))

    def assert_failed(self, status: dict, reason: str, requests: int, waits: list) -> None:
        self.assert_resumable_failure(status)
        self.assertEqual(status["errors"], [self.error(1, WIKIPEDIA, reason)])
        self.assertEqual(self.services.count(WIKIPEDIA), requests)
        self.assertEqual(self.waits(), waits)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(adapter._wikipedia_geosearch_cache, {})

    def test_the_asked_wait_is_kept(self) -> None:
        past = "Wed, 21 Oct 2015 07:28:00 GMT"
        for headers, wait in (
            ({"Retry-After": "7"}, 7.0),
            ({"Retry-After": "30"}, 30.0),
            ({"Retry-After": "0"}, 0.0),
            ({"Retry-After": past}, 0.0),
            ({}, 5.0),
            ({"Retry-After": "soon"}, 5.0),
            ({"Retry-After": "-3"}, 5.0),
        ):
            with self.subTest(headers=headers):
                status = self.attempt((429, headers))

                self.assertEqual(status["status"], "completed")
                self.assertEqual(self.services.count(WIKIPEDIA), 2)
                self.assertEqual(self.waits(), [wait])

    def test_a_long_wait_fails_at_once(self) -> None:
        for value in ("31", "3600", "Fri, 01 Jan 2100 00:00:00 GMT"):
            with self.subTest(value):
                status = self.attempt((429, {"Retry-After": value}))

                self.assert_failed(status, "HTTP 429", 1, [])

    def test_at_most_three_requests(self) -> None:
        self.assert_failed(self.attempt(429, 429, 429, "ok"), "HTTP 429", 3, [5.0, 5.0])
        self.assertEqual(self.attempt(429, 429)["status"], "completed")

    def test_other_failures_keep_one_retry(self) -> None:
        self.assertEqual(self.attempt("timeout", 429)["status"], "completed")
        self.assertEqual(self.waits(), [2.0, 5.0])
        self.assertEqual(self.attempt(429, 503)["status"], "completed")
        self.assert_failed(self.attempt(429, "timeout", "timeout"), "timed out", 3, [5.0, 2.0])
        self.assert_failed(self.attempt("timeout", "timeout"), "timed out", 2, [2.0])
        self.assert_failed(self.attempt(503, 429, 503), "HTTP 503", 3, [2.0, 5.0])

    def test_messages_hold_no_position_or_address(self) -> None:
        status = self.attempt(429, 429, 429)

        for text in ("1.5", "2.5", "http", "wikipedia.test"):
            self.assertNotIn(text, status["errors"][0])


class SavedListTests(LandmarkTestCase):
    def saved_lists(self, job_id: str) -> dict:
        path = self.store.job_dir(job_id) / "landmarks.json"
        return json.loads(path.read_text("utf-8"))

    def test_lists_are_saved_as_sent_and_not_returned(self) -> None:
        self.geocoding["wikipedia_limit"] = 1
        self.services.script[WIKIPEDIA] = [articles(article("Near", 1), article("Far", 900))]
        job_id = self.make_job(2)

        self.assertEqual(self.run_job(job_id)["status"], "completed")

        nearest, known = self.lists(self.user_prompt())
        saved = {"nearest": nearest, "best_known": known}
        self.assertEqual(self.saved_lists(job_id), {"photo-1": saved, "photo-2": saved})
        result = (self.store.job_dir(job_id) / "result.json").read_text("utf-8")
        self.assertNotIn("best_known", result)
        self.assertNotIn("0.90 km", result)

    def test_written_before_the_model_call_and_replaced_on_resume(self) -> None:
        self.services.script[WIKIPEDIA] = [articles(article("Before"))]
        self.server.script[PHOTO] = ["timeout"]
        job_id = self.make_job(1)

        self.assert_resumable_failure(self.run_job(job_id))
        self.assertEqual(
            self.names(self.saved_lists(job_id)["photo-1"]["nearest"]), ["Before"]
        )

        adapter._wikipedia_geosearch_cache.clear()
        self.services.script[WIKIPEDIA] = [articles(article("After"))]
        self.assertEqual(self.run_job(job_id)["status"], "completed")
        self.assertEqual(list(self.saved_lists(job_id)), ["photo-1"])
        self.assertEqual(
            self.names(self.saved_lists(job_id)["photo-1"]["nearest"]), ["After"]
        )

    def test_a_write_failure_does_not_fail_the_photo(self) -> None:
        job_id = self.make_job(1)
        with (
            patch.object(self.store, "save_landmarks", side_effect=OSError("disk 1.5, 2.5")),
            patch.object(self.runner.logger, "warning") as warning,
        ):
            status = self.run_job(job_id)

        self.assertEqual(status["status"], "completed")
        warning.assert_called_once_with(
            "job_landmarks_write_failed job_id=%s photo_id=%s error=%s",
            job_id,
            "photo-1",
            "OSError",
        )

    def test_a_damaged_file_is_replaced(self) -> None:
        for content in ("{broken", "[]"):
            with self.subTest(content):
                self.setUp()
                job_id = self.make_job(1)
                (self.store.job_dir(job_id) / "landmarks.json").write_text(content, "utf-8")

                self.assertEqual(self.run_job(job_id)["status"], "completed")

                self.assertEqual(list(self.saved_lists(job_id)), ["photo-1"])

    def test_deleted_with_the_job(self) -> None:
        job_id = self.make_job(1)
        self.run_job(job_id)

        self.store.delete_job(job_id)

        self.assertFalse(self.store.job_dir(job_id).exists())


if __name__ == "__main__":
    unittest.main()

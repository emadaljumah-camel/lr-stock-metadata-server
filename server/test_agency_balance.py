"""Shoot limits, place views and their order. All model replies are simulated."""

from __future__ import annotations

import hashlib
import io
import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
from PIL import Image

from . import config
from .agency_balance import (
    EARTH_RADIUS_METERS,
    BalanceSettings,
    PhotoFacts,
    distance_meters,
    load_balance_settings,
    over_location_limit,
    over_maximum_share,
    priority_place_views,
    read_photo_facts,
    split_periods,
    split_shoots,
)
from .agency_reviewer import (
    AgencyReviewFailure,
    _build_commercial_recovery_system_prompt,
    _build_dedup_system_prompt,
    _build_duplicate_confirmation_system_prompt,
    _build_place_view_system_prompt,
    _build_review_system_prompt,
    _parse_place_views,
    review_agency_assignments,
)
from .job_models import JobPhotoResult
from .test_job_reliability import ReliabilityTestCase


START = datetime(2026, 3, 1, 10, 0, 0)
OFF = {
    "maximum_getty_ratio": 1.0,
    "minimum_getty_ratio": 0,
    "place_views": 0,
    "place_views_large_shoot": 0,
    "maximum_per_location": 0,
}
REVIEW = "agency_review_decisions"
RECOVERY = "commercial_recovery_decisions"
PICK = "agency_place_views"
DEDUP = "agency_duplicate_groups"
CONFIRMATION = "agency_duplicate_confirmation"


def north(meters: float, latitude: float = 10.0) -> tuple[float, float]:
    return (latitude + math.degrees(meters / EARTH_RADIUS_METERS), 20.0)


def spread(index: int) -> tuple[float, float]:
    """About 1.1 km apart: one shoot, and each photo its own location."""
    return north(index * 1100)


def jpeg(position=None, captured: datetime | None = None) -> bytes:
    exif = Image.Exif()
    if position:
        degrees = []
        for value in position:
            whole = int(value)
            minutes = int((value - whole) * 60)
            degrees.append(
                (float(whole), float(minutes), ((value - whole) * 60 - minutes) * 60)
            )
        exif[0x8825] = {1: "N", 2: degrees[0], 3: "E", 4: degrees[1]}
    if captured:
        exif[0x8769] = {36867: captured.strftime("%Y:%m:%d %H:%M:%S")}
    buffer = io.BytesIO()
    Image.new("RGB", (32, 24), "white").save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


class SettingsTests(unittest.TestCase):
    def load(self, balance) -> BalanceSettings:
        data = {"metadata": {"agency_review": {"balance": balance}}}
        with patch.object(config, "CONFIG", data):
            return load_balance_settings()

    def test_defaults(self) -> None:
        self.assertEqual(
            self.load({}),
            BalanceSettings(8, 0.30, 0.10, 1, 2, 40, 3, 300.0, 10.0),
        )

    def test_yaml_values_and_off_values(self) -> None:
        loaded = self.load({**OFF, "minimum_shoot_size": 5})

        self.assertEqual(loaded.minimum_shoot_size, 5)
        self.assertEqual(loaded.maximum_getty_ratio, 1.0)
        self.assertEqual(loaded.minimum_getty_ratio, 0)
        self.assertEqual(loaded.place_views, 0)
        self.assertEqual(loaded.place_views_large_shoot, 0)
        self.assertEqual(loaded.maximum_per_location, 0)

    def test_unusable_values_give_the_default(self) -> None:
        for value in ("many", -1, True, float("nan"), [1]):
            with self.subTest(value=value):
                loaded = self.load(
                    {name: value for name in BalanceSettings.__dataclass_fields__}
                )
                self.assertEqual(loaded, BalanceSettings())
        self.assertEqual(self.load({"maximum_getty_ratio": 30}), BalanceSettings())

    def test_period_length(self) -> None:
        for raw, expected in (
            (0, 0.0),
            ("2.5", 2.5),
            (15, 15.0),
            (float("inf"), 10.0),
            (-0.1, 10.0),
            (False, 10.0),
            (None, 10.0),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self.load({"period_minutes": raw}).period_minutes, expected
                )

    def test_shoot_size_limits(self) -> None:
        settings = BalanceSettings()

        self.assertEqual(
            [settings.place_view_count(size) for size in (7, 8, 39, 40)],
            [0, 1, 1, 2],
        )
        self.assertEqual(BalanceSettings(place_views=0).place_view_count(39), 0)
        self.assertEqual(BalanceSettings(place_views=0).place_view_count(40), 2)
        self.assertEqual(
            BalanceSettings(place_views_large_shoot=0).place_view_count(40), 0
        )

    def test_share_rounding(self) -> None:
        settings = BalanceSettings()

        self.assertEqual(
            [settings.minimum_getty_count(n) for n in (8, 9, 10, 19, 20, 39, 40)],
            [0, 0, 1, 1, 2, 3, 4],
        )
        self.assertEqual(
            [settings.maximum_getty_count(n) for n in (8, 10, 11, 20, 70)],
            [3, 3, 4, 6, 21],
        )
        # 0.07 * 100 is slightly above 7 as a float.
        self.assertEqual(
            BalanceSettings(maximum_getty_ratio=0.07).maximum_getty_count(100), 7
        )


class FactsAndShootTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "photo.jpg"

    def facts(self, data: bytes) -> PhotoFacts:
        self.path.write_bytes(data)
        return read_photo_facts(self.path)

    def test_position_and_time_are_read_from_the_preview(self) -> None:
        facts = self.facts(jpeg((10.5, 20.25), START))

        self.assertEqual(facts.captured, START)
        self.assertAlmostEqual(facts.position[0], 10.5, places=5)
        self.assertAlmostEqual(facts.position[1], 20.25, places=5)

    def test_xmp_time_is_used_and_a_date_alone_is_not(self) -> None:
        with_time = jpeg() + (
            b'<x exif:DateTimeOriginal="2026-03-01T10:00:00.50+03:00"/>'
        )
        date_only = jpeg() + (
            b"<photoshop:DateCreated>2026-03-01</photoshop:DateCreated>"
        )

        self.assertEqual(self.facts(with_time).captured, START)
        self.assertIsNone(self.facts(date_only).captured)

    def test_unreadable_values_are_missing(self) -> None:
        self.assertEqual(self.facts(jpeg()), PhotoFacts())
        self.assertEqual(read_photo_facts(self.path.with_name("none.jpg")), PhotoFacts())

    def shoots(self, *facts: PhotoFacts) -> list[list[str]]:
        ids = [f"p{n}" for n in range(len(facts))]
        return split_shoots(ids, dict(zip(ids, facts)))

    def test_sixty_minute_gap(self) -> None:
        for extra, expected in ((0, [["p0", "p1"]]), (1, [["p0"], ["p1"]])):
            later = START + timedelta(minutes=60, seconds=extra)
            self.assertEqual(
                self.shoots(PhotoFacts(north(0), START), PhotoFacts(north(0), later)),
                expected,
            )

    def test_five_kilometre_step(self) -> None:
        for meters, expected in (
            (4999.9, [["p0", "p1"]]),
            (5000.1, [["p0"], ["p1"]]),
        ):
            self.assertEqual(
                self.shoots(
                    PhotoFacts(north(0), START), PhotoFacts(north(meters), START)
                ),
                expected,
            )

    def test_time_order_decides_and_job_order_is_kept_inside(self) -> None:
        later = START + timedelta(hours=5)

        self.assertEqual(
            self.shoots(
                PhotoFacts(north(0), later),
                PhotoFacts(north(0), START),
                PhotoFacts(north(0), later),
            ),
            [["p1"], ["p0", "p2"]],
        )

    def test_one_missing_time_uses_job_order_and_distance_only(self) -> None:
        self.assertEqual(
            self.shoots(
                PhotoFacts(north(0), START + timedelta(days=3)),
                PhotoFacts(north(100)),
                PhotoFacts(north(200), START),
                PhotoFacts(north(9000), START),
            ),
            [["p0", "p1", "p2"], ["p3"]],
        )

    def test_missing_position_does_not_split(self) -> None:
        self.assertEqual(
            self.shoots(
                PhotoFacts(north(0), START),
                PhotoFacts(None, START),
                PhotoFacts(north(100), START),
                PhotoFacts(None, START),
                PhotoFacts(north(9000), START),
            ),
            [["p0", "p1", "p2", "p3"], ["p4"]],
        )


class PeriodTests(unittest.TestCase):
    def periods(self, *seconds, minutes=10.0, shoots=None):
        """Periods of photos captured ``seconds`` after START; None is no time."""
        ids = [f"p{n}" for n in range(len(seconds))]
        facts = {
            pid: PhotoFacts(
                north(0),
                None if value is None else START + timedelta(seconds=value),
            )
            for pid, value in zip(ids, seconds)
        }
        shoots = [[ids[n] for n in shoot] for shoot in shoots] if shoots else [ids]
        found = split_periods(shoots, facts, minutes)
        return [found[pid] for pid in ids]

    def test_ten_minutes_exactly_starts_the_second_period(self) -> None:
        self.assertEqual(
            self.periods(0, 599, 600, 1199, 1200),
            [(0, 0), (0, 0), (0, 1), (0, 1), (0, 2)],
        )

    def test_counted_from_the_earliest_capture_not_the_first_in_the_job(self) -> None:
        self.assertEqual(self.periods(600, 0, 599), [(0, 1), (0, 0), (0, 0)])

    def test_each_shoot_counts_for_itself(self) -> None:
        self.assertEqual(
            self.periods(0, 60, 7200, 7260, shoots=[[0, 1], [2, 3]]),
            [(0, 0), (0, 0), (1, 0), (1, 0)],
        )

    def test_a_missing_time_makes_that_shoot_one_period(self) -> None:
        self.assertEqual(
            self.periods(0, None, 3000, 7200, 9000, shoots=[[0, 1, 2], [3, 4]]),
            [(0, 0), (0, 0), (0, 0), (1, 0), (1, 3)],
        )

    def test_zero_makes_the_whole_job_one_period(self) -> None:
        self.assertEqual(
            set(self.periods(0, 3000, 90000, minutes=0, shoots=[[0, 1], [2]])),
            {(0, 0)},
        )

    def test_other_lengths_and_extreme_values(self) -> None:
        self.assertEqual(self.periods(5, 11, 17, minutes=0.1)[1:], [(0, 1), (0, 2)])
        self.assertEqual(self.periods(0, 3600, minutes=1e308), [(0, 0), (0, 0)])
        self.assertNotEqual(*self.periods(0, 1, minutes=5e-324))


class PlaceViewPriorityTests(unittest.TestCase):
    def priority(self, positions, *, scores=None, getty=None, maximum=3):
        ids = list(positions)
        return priority_place_views(
            photo_ids=ids,
            getty_ids=ids if getty is None else getty,
            facts={pid: PhotoFacts(position, START) for pid, position in positions.items()},
            scores=scores or {pid: (80, 80) for pid in ids},
            place_views=set(ids),
            maximum=maximum,
            radius_meters=300,
        )

    def test_one_per_location_by_score_then_technical_then_job(self) -> None:
        here = {f"p{n}": north(n) for n in range(4)}

        self.assertEqual(self.priority(here), {"p0"})
        self.assertEqual(
            self.priority(here, scores={**{p: (80, 80) for p in here}, "p2": (81, 10)}),
            {"p2"},
        )
        self.assertEqual(
            self.priority(here, scores={**{p: (80, 80) for p in here}, "p3": (80, 81)}),
            {"p3"},
        )

    def test_radius_counts_from_views_with_priority_only(self) -> None:
        # p1 is within the radius of p0; p2 is only near p1, which has none.
        positions = {"p0": north(0), "p1": north(299.9), "p2": north(500)}

        self.assertEqual(self.priority(positions), {"p0", "p2"})
        self.assertEqual(self.priority({"p0": north(0), "p1": north(300.1)}), {"p0", "p1"})

    def test_off_without_position_and_removed_views(self) -> None:
        here = {"p0": north(0), "p1": north(0), "p2": None, "p3": None}

        self.assertEqual(self.priority(here), {"p0", "p2", "p3"})
        self.assertEqual(self.priority(here, maximum=0), set(here))
        self.assertEqual(self.priority(here, getty=["p1"]), {"p1"})


class LocationAndShareTests(unittest.TestCase):
    def over(
        self,
        facts,
        *,
        scores=None,
        place_views=(),
        maximum=3,
        getty=None,
        periods=None,
    ):
        ids = list(facts)
        return over_location_limit(
            photo_ids=ids,
            getty_ids=ids if getty is None else getty,
            facts=facts,
            periods=periods or {pid: (0, 0) for pid in ids},
            scores=scores or {pid: (80, 80) for pid in ids},
            place_views=set(place_views),
            maximum=maximum,
            radius_meters=300,
        )

    def test_three_stay_and_the_fourth_moves(self) -> None:
        facts = {f"p{n}": PhotoFacts(north(n), START) for n in range(4)}

        self.assertEqual(self.over(dict(list(facts.items())[:3])), [])
        self.assertEqual(self.over(facts), ["p3"])
        self.assertEqual(self.over(facts, maximum=0), [])

    def test_just_inside_and_outside_the_radius(self) -> None:
        for meters, moved in ((299.9, ["p3"]), (300.1, [])):
            facts = {f"p{n}": PhotoFacts(north(0), START) for n in range(3)}
            facts["p3"] = PhotoFacts(north(meters), START)
            self.assertAlmostEqual(distance_meters(north(0), north(meters)), meters, 3)
            self.assertEqual(self.over(facts), moved)

    def test_order_is_place_view_then_getty_then_technical_then_job(self) -> None:
        facts = {f"p{n}": PhotoFacts(north(0), START) for n in range(5)}
        scores = {
            "p0": (80, 80),
            "p1": (80, 80),
            "p2": (90, 70),
            "p3": (80, 90),
            "p4": (10, 75),
        }

        self.assertEqual(
            self.over(facts, scores=scores, place_views=["p4"]), ["p0", "p1"]
        )
        self.assertEqual(
            self.over(facts, scores={pid: (80, 80) for pid in facts}), ["p3", "p4"]
        )

    def test_photos_without_position_are_not_counted(self) -> None:
        facts = {f"p{n}": PhotoFacts(None, START) for n in range(5)}
        facts.update({f"q{n}": PhotoFacts(north(0), START) for n in range(3)})

        self.assertEqual(self.over(facts), [])

    def test_each_period_has_its_own_three(self) -> None:
        facts = {f"p{n}": PhotoFacts(north(0), START) for n in range(8)}
        two = {pid: (0, n // 4) for n, pid in enumerate(facts)}

        self.assertEqual(self.over(facts, periods=two), ["p3", "p7"])
        self.assertEqual(self.over(facts), ["p3", "p4", "p5", "p6", "p7"])

    def share(self, size, getty, *, scores=None, place_views=()):
        ids = [f"p{n}" for n in range(size)]
        return over_maximum_share(
            photo_ids=ids,
            shoots=[ids],
            getty_ids={ids[n] for n in getty},
            scores=scores or {pid: (80, 80) for pid in ids},
            place_views=set(place_views),
            settings=BalanceSettings(),
        )

    def test_shoot_of_seven_has_no_maximum_and_eight_keeps_three(self) -> None:
        self.assertEqual(self.share(7, range(7)), [])
        self.assertEqual(len(self.share(8, range(8))), 5)

    def test_lowest_and_then_later_move_first_and_place_views_stay(self) -> None:
        scores = {f"p{n}": (80, 80) for n in range(10)}
        scores.update(p0=(10, 76), p1=(75, 90), p2=(75, 76))

        self.assertEqual(
            self.share(10, range(5), scores=scores, place_views=["p0"]), ["p2", "p1"]
        )
        self.assertEqual(self.share(10, range(5)), ["p4", "p3"])


class FakeClient:
    """Answers by schema name from the scripted scores, picks and groups."""

    def __init__(self) -> None:
        self.scores: dict[str, tuple[str, int, int]] = {}
        self.picks: list[list[str]] = []
        self.groups: list[list[str]] = []
        self.keep: list[str] = []
        self.requests: list[tuple[str, list[str]]] = []
        self.fail_at: int | None = None
        # Replaces the confirmation reply: ids -> (same_sequence, kept ids).
        self.confirm = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def count(self, name: str) -> int:
        return sum(request[0] == name for request in self.requests)

    def create(self, *, model, messages, response_format):
        name = response_format["json_schema"]["name"]
        content = messages[1]["content"]
        ids = [
            part["text"].split(";")[0].removeprefix("PHOTO_ID: ")
            for part in content
            if part.get("text", "").startswith("PHOTO_ID: ")
        ]
        if name in (PICK, DEDUP):
            metadata = json.loads(content[0]["text"].split("\n", 1)[1])
            ids = [item["photo_id"] for item in metadata]
        self.requests.append((name, ids))
        if self.fail_at == len(self.requests):
            raise openai.APITimeoutError(request=httpx.Request("POST", "http://x"))
        reply = json.dumps(self.reply(name, ids))
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content=reply)
                )
            ]
        )

    def reply(self, name: str, ids: list[str]) -> dict:
        if name == PICK:
            picks = next(
                (group for group in self.picks if set(group) <= set(ids)), []
            )
            return {
                "picks": [
                    {"photo_id": pid, "reason": f"shows the place {pid}"}
                    for pid in picks
                ]
            }
        if name == DEDUP:
            return {
                "duplicate_groups": [
                    {
                        "sequence_id": f"set-{n}",
                        "photo_ids": group,
                        "maximum_to_keep": 1,
                        "reason": "same scene",
                    }
                    for n, group in enumerate(self.groups)
                ]
            }
        if name == CONFIRMATION:
            same, kept = (
                self.confirm(ids)
                if self.confirm
                else (True, [pid for pid in self.keep if pid in ids])
            )
            return {"same_sequence": same, "keep_photo_ids": kept, "reason": "same"}
        return {
            "decisions": [
                {
                    "photo_id": pid,
                    "selected_agency": self.scores[pid][0],
                    "technical_score": self.scores[pid][1],
                    "getty_score": self.scores[pid][2],
                    "differentiated": True,
                    "getty_usage": "commercial",
                    "reason": "visible evidence",
                }
                for pid in ids
            ]
        }


class ReviewCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.client = FakeClient()
        self.results: list[JobPhotoResult] = []
        self.paths: dict[str, Path] = {}
        self.review_config: dict = {"model": "test-model"}
        self.saved: str = "{}"
        for patcher in (
            patch.object(
                config, "CONFIG", {"metadata": {"agency_review": self.review_config}}
            ),
            patch(
                "server.agency_reviewer._create_review_client",
                return_value=self.client,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(
        self,
        count: int,
        *,
        getty: dict[int, int] | None = None,
        position=spread,
        captured=lambda n: START + timedelta(minutes=n),
        technical: int = 80,
        editorial: bool = True,
    ) -> list[str]:
        """Add photos; ``getty`` maps a number in this set to its Getty score."""
        added = []
        for n in range(count):
            number = len(self.results) + 1
            photo_id = f"p{number:02d}"
            path = self.folder / f"{photo_id}.jpg"
            path.write_bytes(jpeg(position(n), captured(n)))
            self.paths[photo_id] = path
            self.results.append(
                JobPhotoResult(
                    photo_id=photo_id,
                    title=photo_id,
                    description=photo_id,
                    keywords=["test"],
                    agency_instruction="agency:adobe_shutterstock",
                    editorial=editorial,
                    commercial=not editorial,
                    reason="first pass " + "x" * 488,
                )
            )
            score = (getty or {}).get(n)
            self.client.scores[photo_id] = (
                ("getty", technical, score)
                if score
                else ("adobe_shutterstock", technical, 50)
            )
            added.append(photo_id)
        return added

    def review(self) -> list[JobPhotoResult]:
        def save(state: dict) -> None:
            self.saved = json.dumps(state)

        return review_agency_assignments(
            results=self.results,
            preview_paths=self.paths,
            checkpoint=json.loads(self.saved),
            save_checkpoint=save,
        )

    @staticmethod
    def getty(reviewed: list[JobPhotoResult]) -> list[str]:
        return [
            item.photo_id
            for item in reviewed
            if item.agency_instruction.startswith("agency:getty")
        ]

    def summary(self) -> dict:
        return json.loads(self.saved)["summary"]

    def pick_requests(self) -> list[tuple[list[str], int]]:
        """Candidates and requested number of each pick, from the checkpoint."""
        picks = json.loads(self.saved).get("place_view_picks", {})
        return [(item["photo_ids"], item["requested"]) for item in picks.values()]


class PlaceViewTests(ReviewCase):
    def test_no_pick_for_seven_and_one_pick_for_eight(self) -> None:
        self.add(7)
        self.review()
        self.assertEqual(self.client.count(PICK), 0)

        self.setUp()
        ids = self.add(8)
        self.client.picks = [[ids[2]]]
        reviewed = self.review()

        self.assertEqual(self.client.count(PICK), 1)
        self.assertEqual(self.pick_requests(), [(ids, 1)])
        self.assertEqual(self.getty(reviewed), [ids[2]])
        moved = reviewed[2]
        self.assertIn("balance:place_view moved in", moved.reason)
        self.assertIn("getty=50", moved.reason)
        self.assertEqual(moved.agency_instruction, "agency:getty_editorial")
        self.assertTrue(moved.editorial)
        self.assertEqual(self.summary()["balance_moves"]["place_view"], 1)

    def test_thirty_nine_and_forty_photos(self) -> None:
        for size, requested in ((39, 1 + 3), (40, 2 + 4)):
            with self.subTest(size):
                self.setUp()
                ids = self.add(size, position=lambda n: north(n * 400))
                self.review()
                self.assertEqual(self.pick_requests(), [(ids, requested)])

    def test_later_picks_only_fill_up_to_the_minimum(self) -> None:
        ids = self.add(20, getty={0: 90})
        self.client.picks = [[ids[5], ids[6]]]

        reviewed = self.review()

        # One Getty photo, minimum 2: base 1 plus a shortfall of 1.
        self.assertEqual(self.pick_requests(), [(ids, 2)])
        self.assertEqual(self.getty(reviewed), [ids[0], ids[5]])

    def test_later_picks_are_used_while_under_the_minimum(self) -> None:
        ids = self.add(20)
        self.client.picks = [[ids[5], ids[6], ids[7]]]

        reviewed = self.review()

        self.assertEqual(self.pick_requests(), [(ids, 3)])
        self.assertEqual(self.getty(reviewed), [ids[5], ids[6]])

    def test_existing_getty_pick_counts_as_the_place_view(self) -> None:
        ids = self.add(8, getty={0: 90})
        self.client.picks = [[ids[0]]]

        reviewed = self.review()

        self.assertIn(ids[0], self.pick_requests()[0][0])
        self.assertEqual(self.getty(reviewed), [ids[0]])
        self.assertEqual(self.summary()["balance_moves"]["place_view"], 0)

    def test_weak_photos_are_not_candidates_and_none_means_no_request(self) -> None:
        ids = self.add(7)
        self.add(1, technical=74, captured=lambda n: START)
        self.review()
        self.assertEqual(self.pick_requests(), [(ids, 1)])

        self.setUp()
        self.add(8, technical=74)
        self.review()
        self.assertEqual(self.client.count(PICK), 0)

    def test_one_request_per_shoot_with_its_own_sheets(self) -> None:
        first = self.add(8, getty={0: 90, 1: 90})
        second = self.add(8, captured=lambda n: START + timedelta(days=1, minutes=n))
        self.client.picks = [[first[2]], [second[0]]]
        self.client.groups = [[first[0], first[1]]]
        self.client.keep = [first[0]]

        reviewed = self.review()

        self.assertEqual(self.client.count(PICK), 2)
        self.assertEqual(self.getty(reviewed), [first[0], first[2], second[0]])
        sheets = sorted(p.name for p in (self.folder / "_resized_for_ai").glob("agency_*"))
        self.assertEqual(
            sheets,
            [
                "agency_global_finalists_01.jpg",
                "agency_place_views_0001_01.jpg",
                "agency_place_views_0002_01.jpg",
            ],
        )

    def test_saved_pick_needs_the_same_candidates_and_number(self) -> None:
        ids = self.add(8)
        self.client.picks = [[ids[0]]]
        self.review()
        self.review()
        self.assertEqual(self.client.count(PICK), 1)

        state = json.loads(self.saved)
        state["place_view_picks"]["shoot-0001"]["requested"] = 2
        self.saved = json.dumps(state)
        self.review()
        self.assertEqual(self.client.count(PICK), 2)

        state = json.loads(self.saved)
        state["place_view_picks"]["shoot-0001"]["photo_ids"] = ids[1:]
        self.saved = json.dumps(state)
        self.review()
        self.assertEqual(self.client.count(PICK), 3)

    def test_invalid_replies_are_rejected(self) -> None:
        good = {"photo_id": "a", "reason": "view"}
        for picks in (
            None,
            [good, {"photo_id": "b", "reason": "view"}],
            [{"photo_id": "z", "reason": "view"}],
            [{"photo_id": "a", "reason": " "}],
            ["a"],
        ):
            with self.subTest(picks=picks), self.assertRaises(ValueError):
                _parse_place_views({"picks": picks}, ["a", "b"], 1)
        with self.assertRaises(ValueError):
            _parse_place_views({"picks": [good, good]}, ["a"], 2)
        self.assertEqual(_parse_place_views({"picks": []}, ["a"], 1), [])


class LargeShootTests(ReviewCase):
    def shoot(self, size: int) -> list[str]:
        """A new single shoot of ``size`` photos, none at Getty."""
        self.setUp()
        # One group review window, so that the picks are what's counted.
        self.review_config.update(batch_size=1000)
        return self.add(size)

    def pick_sizes(self) -> list[tuple[int, int]]:
        return [(len(ids), requested) for ids, requested in self.pick_requests()]

    def sent(self) -> list[list[str]]:
        return [ids for name, ids in self.client.requests if name == PICK]

    def test_request_sizes_and_numbers_asked_for(self) -> None:
        # Fewer than 10% are Getty, so the number asked for grows with the shoot.
        for size, groups, per_group, requested in (
            (101, [51, 50], 12, 12),
            (250, [84, 83, 83], 27, 27),
            (500, [100] * 5, 20, 52),
        ):
            with self.subTest(size):
                ids = self.shoot(size)
                # Every group picks its first photo, so there is a final request.
                starts = [sum(groups[:n]) for n in range(len(groups))]
                self.client.picks = [[ids[start]] for start in starts]

                self.review()

                *group_requests, final = self.sent()
                self.assertEqual([len(group) for group in group_requests], groups)
                self.assertEqual(sum(group_requests, []), ids)
                self.assertEqual(final, [ids[start] for start in starts])
                self.assertEqual(
                    [number for _, number in self.pick_sizes()],
                    [per_group] * len(groups) + [requested],
                )

    def test_one_hundred_candidates_take_the_single_request(self) -> None:
        ids = self.shoot(100)
        self.client.picks = [[ids[3]]]

        reviewed = self.review()

        self.assertEqual(self.sent(), [ids])
        self.assertEqual(self.pick_requests(), [(ids, 2 + 10)])
        self.assertEqual(
            list(json.loads(self.saved)["place_view_picks"]), ["shoot-0001"]
        )
        self.assertEqual(self.getty(reviewed), [ids[3]])
        self.assertEqual(
            [p.name for p in (self.folder / "_resized_for_ai").glob("*_0001_01.jpg")],
            ["agency_place_views_0001_01.jpg"],
        )

    def test_final_reply_decides_from_picks_in_job_order(self) -> None:
        ids = self.shoot(101)
        # A request gets the first list it holds in full. The first list spans
        # both groups, so only the final request gets it.
        self.client.picks = [[ids[70], ids[9]], [ids[9], ids[5]], [ids[70]]]

        reviewed = self.review()

        self.assertEqual(self.sent()[-1], [ids[5], ids[9], ids[70]])
        self.assertEqual(self.getty(reviewed), [ids[9], ids[70]])
        self.assertNotIn("balance:", reviewed[5].reason)
        self.assertEqual(self.summary()["balance_moves"]["place_view"], 2)

    def test_no_group_picks_means_no_final_request(self) -> None:
        self.shoot(101)

        reviewed = self.review()

        self.assertEqual([len(ids) for ids in self.sent()], [51, 50])
        self.assertEqual(self.getty(reviewed), [])
        self.assertIn("final", json.loads(self.saved))

    def test_too_many_group_picks_are_divided_again(self) -> None:
        ids = self.shoot(10)
        self.client.picks = [[ids[n]] for n in (0, 4, 7)]

        with patch("server.agency_reviewer.PLACE_VIEW_MAXIMUM_CANDIDATES", 2):
            self.review()

        # Five groups of 2 give 3 picks, which is still above 2.
        self.assertEqual([len(group) for group in self.sent()], [2] * 5 + [2, 1, 2])
        self.assertEqual(self.sent()[5], [ids[0], ids[4]])

    def test_stop_at_each_group_and_final_then_resume(self) -> None:
        def build() -> None:
            ids = self.shoot(101)
            self.client.picks = [[ids[5]], [ids[70]]]

        build()
        expected = [item.model_dump() for item in self.review()]
        clean = list(self.client.requests)
        picks = [n for n, (name, _) in enumerate(clean, start=1) if name == PICK]
        self.assertEqual(len(picks), 3)
        sheets = sorted(
            p.name for p in (self.folder / "_resized_for_ai").glob("*place_views*")
        )
        self.assertEqual(
            [name for name in sheets if name.endswith("_01.jpg")],
            [
                "agency_place_views_0001_01.jpg",
                "agency_place_views_0001_round-1-group-01_01.jpg",
                "agency_place_views_0001_round-1-group-02_01.jpg",
            ],
        )

        for stop in picks:
            with self.subTest(request=stop):
                build()
                self.client.fail_at = stop
                with self.assertRaises(AgencyReviewFailure) as failure:
                    self.review()
                # Only the photos of the failed request are named.
                self.assertEqual(failure.exception.photo_ids, clean[stop - 1][1])
                self.assertNotIn("final", json.loads(self.saved))

                resumed = [item.model_dump() for item in self.review()]

                self.assertEqual(resumed, expected)
                self.assertEqual(
                    self.client.requests, clean[:stop] + clean[stop - 1 :]
                )


class OrderTests(ReviewCase):
    def test_place_view_survives_the_maximum_share(self) -> None:
        ids = self.add(10, getty={n: 90 for n in range(5)})
        self.client.picks = [[ids[7]]]

        reviewed = self.review()

        self.assertEqual(self.getty(reviewed), [ids[0], ids[1], ids[7]])
        self.assertIn("balance:maximum_share moved out", reviewed[4].reason)
        self.assertEqual(
            self.summary()["balance_moves"],
            {"place_view": 1, "location_limit": 0, "maximum_share": 3},
        )

    def test_place_view_can_lose_in_the_duplicate_check(self) -> None:
        ids = self.add(8, getty={0: 90})
        self.client.picks = [[ids[3]]]
        self.client.groups = [[ids[0], ids[3]]]
        self.client.keep = [ids[0]]

        reviewed = self.review()

        self.assertEqual(self.getty(reviewed), [ids[0]])
        self.assertIn("balance:place_view moved in", reviewed[3].reason)
        self.assertIn(f"retained {ids[0]}", reviewed[3].reason)

    def test_location_limit_comes_before_the_maximum_share(self) -> None:
        # Photos 0-4 share a location; 5 and 6 score lower and are elsewhere.
        ids = self.add(
            10,
            getty={0: 90, 1: 89, 2: 88, 3: 87, 4: 86, 5: 74, 6: 75},
            position=lambda n: north(0) if n < 5 else north(n * 400),
        )

        reviewed = self.review()

        # Location first leaves five, then the maximum of three.
        self.assertEqual(self.getty(reviewed), ids[:3])
        self.assertEqual(
            self.summary()["balance_moves"],
            {"place_view": 0, "location_limit": 2, "maximum_share": 2},
        )
        self.assertIn("balance:location_limit moved out", reviewed[3].reason)

    def test_two_shoots_at_one_place_each_keep_their_own_three(self) -> None:
        def build(periods: float) -> list[str]:
            self.setUp()
            self.review_config["balance"] = {"period_minutes": periods}
            first = self.add(4, getty={n: 90 for n in range(4)}, position=lambda n: north(0))
            second = self.add(
                4,
                getty={n: 90 for n in range(4)},
                position=lambda n: north(0),
                captured=lambda n: START + timedelta(minutes=90),
            )
            return first + second

        # Small shoots, so only the location limit applies.
        ids = build(10)
        reviewed = self.review()
        self.assertEqual(self.summary()["shoots"], 1 + 1)
        self.assertEqual(self.getty(reviewed), ids[:3] + ids[4:7])

        ids = build(0)
        self.assertEqual(self.getty(self.review()), ids[:3])

    def test_one_place_in_two_periods_keeps_three_in_each(self) -> None:
        def build(second_start: int) -> list[str]:
            self.setUp()
            self.review_config["balance"] = {"maximum_getty_ratio": 1.0}
            return self.add(
                8,
                getty={n: 90 for n in range(8)},
                position=lambda n: north(0),
                captured=lambda n: START
                + timedelta(seconds=n if n < 4 else second_start + n - 4),
            )

        ids = build(600)
        self.assertEqual(self.getty(self.review()), ids[:3] + ids[4:7])

        ids = build(590)
        self.assertEqual(self.getty(self.review()), ids[:3])

    def test_only_the_best_place_view_of_a_location_goes_first(self) -> None:
        # Three ordinary photos and two weaker place views in one place.
        ids = self.add(
            10,
            getty={0: 90, 1: 89, 2: 88, 3: 76, 4: 75},
            position=lambda n: north(0) if n < 5 else north(n * 400),
            captured=lambda n: START + timedelta(seconds=n),
        )
        self.review_config["balance"] = {"place_views": 2}
        self.client.picks = [[ids[3], ids[4]]]

        reviewed = self.review()

        # p04 takes a place; p05 competes by score and loses to p01 and p02.
        self.assertEqual(self.getty(reviewed), [ids[0], ids[1], ids[3]])
        self.assertIn("balance:location_limit moved out", reviewed[2].reason)
        self.assertIn("balance:location_limit moved out", reviewed[4].reason)
        self.assertEqual(self.summary()["balance_moves"]["maximum_share"], 0)

    def test_a_place_view_without_priority_is_not_protected_from_the_maximum(
        self,
    ) -> None:
        # p04 and p05 share a place in different periods.
        ids = self.add(
            10,
            getty={0: 90, 1: 89, 2: 88, 3: 76, 4: 75},
            position=lambda n: north(0) if n in (3, 4) else north(n * 400),
            captured=lambda n: START + timedelta(minutes=15 if n == 4 else 0, seconds=n),
        )
        self.review_config["balance"] = {"place_views": 2}
        self.client.picks = [[ids[3], ids[4]]]

        reviewed = self.review()

        self.assertEqual(self.getty(reviewed), [ids[0], ids[1], ids[3]])
        self.assertIn("balance:maximum_share moved out", reviewed[4].reason)
        self.assertEqual(self.summary()["balance_moves"]["location_limit"], 0)

    def test_every_setting_off_leaves_the_earlier_moves(self) -> None:
        ids = self.add(
            12, getty={n: 90 for n in range(8)}, position=lambda n: north(0)
        )
        self.client.picks = [[ids[9]]]
        self.client.groups = [[ids[0], ids[1]]]
        self.client.keep = [ids[0]]
        self.review_config["balance"] = OFF

        reviewed = self.review()

        self.assertEqual(self.client.count(PICK), 0)
        self.assertEqual(self.getty(reviewed), [ids[0], *ids[2:8]])
        self.assertEqual(sum(self.summary()["balance_moves"].values()), 0)
        self.assertFalse(any("balance:" in item.reason for item in reviewed))

    def test_missing_position_and_time_are_reported_and_tolerated(self) -> None:
        ids = self.add(
            8,
            getty={n: 90 for n in range(8)},
            position=lambda n: None if n < 5 else north(0),
            captured=lambda n: None if n == 0 else START + timedelta(days=n),
        )

        reviewed = self.review()

        self.assertEqual(self.summary()["photos_without_position"], 5)
        self.assertEqual(self.summary()["shoots"], 1)
        self.assertEqual(self.summary()["balance_moves"]["location_limit"], 0)
        self.assertEqual(self.getty(reviewed), ids[:3])

    def test_old_config_with_target_ratio_still_works(self) -> None:
        self.review_config["target_getty_ratio"] = 0.20
        self.add(2)

        self.review()

        self.assertFalse(any(key.startswith("target") for key in self.summary()))


class ResumeTests(ReviewCase):
    def build(self) -> None:
        self.setUp()
        self.review_config.update(batch_size=10, batch_overlap=0)
        first = self.add(10, getty={0: 90, 1: 89}, editorial=False)
        second = self.add(
            10,
            getty={0: 88},
            captured=lambda n: START + timedelta(days=1, minutes=n),
        )
        # A commercial near miss for the second look.
        self.client.scores[first[9]] = ("adobe_shutterstock", 85, 70)
        self.client.picks = [[first[4]], [second[4]]]
        self.client.groups = [[first[0], first[1]]]
        self.client.keep = [first[0]]

    def test_stop_at_every_request_then_resume_gives_the_same_result(self) -> None:
        self.build()
        expected = [item.model_dump() for item in self.review()]
        clean = list(self.client.requests)
        self.assertEqual(
            [name for name, _ in clean],
            [REVIEW, REVIEW, RECOVERY, PICK, PICK, DEDUP, CONFIRMATION],
        )
        self.assertEqual([item.model_dump() for item in self.review()][0], expected[0])

        for stop in range(1, len(clean) + 1):
            with self.subTest(stop=clean[stop - 1][0], request=stop):
                self.build()
                self.client.fail_at = stop
                with self.assertRaises(AgencyReviewFailure):
                    self.review()
                self.assertNotIn("final", json.loads(self.saved))

                resumed = [item.model_dump() for item in self.review()]

                self.assertEqual(resumed, expected)
                repeated = [clean[stop - 1]]
                if clean[stop - 1][0] == CONFIRMATION:
                    # As before this change, the overview isn't saved by itself.
                    repeated = [clean[stop - 2], clean[stop - 1]]
                self.assertEqual(
                    self.client.requests, clean[:stop] + repeated + clean[stop:]
                )


class DuplicatePeriodTests(ReviewCase):
    def test_a_group_over_several_periods_is_confirmed_per_period(self) -> None:
        minutes = (0, 1, 10, 11, 20, 35)
        ids = self.add(
            6,
            getty={n: 90 - n for n in range(6)},
            captured=lambda n: START + timedelta(minutes=minutes[n]),
        )
        self.client.groups = [ids]
        self.client.keep = [ids[0], ids[2]]

        reviewed = self.review()

        self.assertEqual(
            [sent for name, sent in self.client.requests if name == CONFIRMATION],
            [ids[0:2], ids[2:4]],
        )
        self.assertEqual(self.getty(reviewed), [ids[0], ids[2], ids[4], ids[5]])
        saved = json.loads(self.saved)["global_finalist"]["decisions"]
        self.assertEqual(
            [item["duplicate_of"] for item in saved],
            [None, ids[0], None, ids[2], None, None],
        )
        sequences = [item["sequence_id"] for item in saved]
        self.assertEqual(sequences[0], sequences[1])
        self.assertEqual(sequences[2], sequences[3])
        self.assertEqual(len(set(sequences)), 4)

    def test_two_groups_with_one_label_in_different_periods_stay_apart(self) -> None:
        ids = self.add(
            4,
            getty={n: 90 - n for n in range(4)},
            captured=lambda n: START + timedelta(minutes=10 * (n % 2)),
        )
        self.client.groups = [ids]
        self.client.keep = [ids[0], ids[1]]

        reviewed = self.review()

        self.assertEqual(self.getty(reviewed), ids[:2])
        self.assertIn(f"retained {ids[0]}", reviewed[2].reason)
        self.assertIn(f"retained {ids[1]}", reviewed[3].reason)


class BoundedConfirmationTests(ReviewCase):
    def group(self, size: int) -> list[str]:
        """One proposed group of ``size`` Getty photos in one period."""
        self.setUp()
        self.review_config.update(batch_size=1000, balance=OFF)
        # Earlier photos score higher.
        ids = self.add(
            size,
            getty={n: 100 - n // 4 for n in range(size)},
            captured=lambda n: START + timedelta(seconds=n),
        )
        self.client.groups = [ids]
        self.client.confirm = lambda sent: (True, sent[:2])
        return ids

    def sent(self) -> list[list[str]]:
        return [ids for name, ids in self.client.requests if name == CONFIRMATION]

    def check(self, reviewed, kept: list[str]) -> None:
        self.assertEqual(self.getty(reviewed), kept)
        for item in json.loads(self.saved)["global_finalist"]["decisions"]:
            self.assertEqual(item["keep_getty"], item["photo_id"] in kept)
            if not item["keep_getty"]:
                self.assertIn(item["duplicate_of"], kept)

    def test_thirty_photos_take_one_request(self) -> None:
        ids = self.group(30)

        reviewed = self.review()

        self.assertEqual(self.sent(), [ids])
        self.check(reviewed, ids[:2])

    def test_thirty_one_photos_take_two_pieces_and_a_last_round(self) -> None:
        ids = self.group(31)

        reviewed = self.review()

        self.assertEqual(
            self.sent(), [ids[:16], ids[16:], [ids[0], ids[1], ids[16], ids[17]]]
        )
        self.check(reviewed, ids[:2])

    def test_seventy_photos_with_an_unrelated_piece(self) -> None:
        ids = self.group(70)
        middle = ids[24:47]
        self.client.confirm = lambda sent: (
            (False, []) if sent == middle else (True, sent[:2])
        )

        reviewed = self.review()

        self.assertEqual(
            self.sent(),
            [ids[:24], middle, ids[47:], [ids[0], ids[1], ids[47], ids[48]]],
        )
        self.check(reviewed, [ids[0], ids[1], *middle])

    def test_unrelated_in_the_last_round_keeps_all_that_reached_it(self) -> None:
        ids = self.group(31)
        self.client.confirm = lambda sent: (
            (False, []) if len(sent) == 4 else (True, sent[:2])
        )

        reviewed = self.review()

        self.check(reviewed, [ids[0], ids[1], ids[16], ids[17]])

    def test_every_request_has_its_own_task_name(self) -> None:
        self.group(31)
        names: list[str] = []
        real = review_agency_assignments.__globals__["call_structured_completion"]

        def record(**kwargs):
            names.append(kwargs["task"])
            return real(**kwargs)

        with patch("server.agency_reviewer.call_structured_completion", record):
            self.review()

        confirmations = [name for name in names if "/confirmation/" in name]
        self.assertEqual(len(confirmations), 3)
        self.assertEqual(len(set(confirmations)), 3)

    def test_survivors_that_do_not_fit_are_divided_again(self) -> None:
        ids = self.group(10)

        with patch("server.agency_reviewer.CONFIRMATION_MAXIMUM_PHOTOS", 4):
            reviewed = self.review()

        self.assertEqual([len(sent) for sent in self.sent()], [4, 3, 3, 3, 3, 4])
        self.check(reviewed, ids[:2])

    def test_a_round_that_removes_nothing_ends_the_rounds(self) -> None:
        ids = self.group(6)
        self.client.confirm = lambda sent: (True, sent)
        self.review_config["maximum_getty_per_sequence"] = 2

        with patch("server.agency_reviewer.CONFIRMATION_MAXIMUM_PHOTOS", 2):
            reviewed = self.review()

        self.assertEqual(len(self.sent()), 3 + 3)
        self.check(reviewed, ids)

    def test_stop_at_each_confirmation_then_resume(self) -> None:
        self.group(31)
        expected = [item.model_dump() for item in self.review()]
        clean = list(self.client.requests)
        stops = [n for n, (name, _) in enumerate(clean, 1) if name == CONFIRMATION]
        self.assertEqual(len(stops), 3)

        for stop in stops:
            with self.subTest(request=stop):
                self.group(31)
                self.client.fail_at = stop
                with self.assertRaises(AgencyReviewFailure) as failure:
                    self.review()
                self.assertEqual(failure.exception.photo_ids, clean[stop - 1][1])
                state = json.loads(self.saved)
                self.assertNotIn("final", state)
                self.assertNotIn("global_finalist", state)

                resumed = [item.model_dump() for item in self.review()]

                self.assertEqual(resumed, expected)


class ConfirmationFailureJobTests(ReliabilityTestCase):
    def test_failed_confirmation_is_resumable_and_routes_nothing(self) -> None:
        job_id = self.make_job(4)
        self.server.scores = {
            "selected_agency": "getty",
            "technical_score": 90,
            "getty_score": 90,
        }
        self.server.group_duplicates = True
        self.server.script[CONFIRMATION] = ["timeout"]

        status = self.run_job(job_id)

        self.assert_resumable_failure(status)
        self.assertIn("duplicate confirmation", status["errors"][0])
        self.assertFalse((self.store.job_dir(job_id) / "result.json").exists())
        self.assertEqual(self.run_job(job_id)["status"], "completed")
        self.assertEqual(self.server.count(CONFIRMATION), 2)


class PickFailureJobTests(ReliabilityTestCase):
    def test_timed_out_or_invalid_pick_is_resumable_and_routes_nothing(self) -> None:
        for name, script in (("timeout", ["timeout"]), ("invalid", ["invalid"] * 3)):
            with self.subTest(name):
                self.setUp()
                job_id = self.make_job(8)
                self.server.script[PICK] = list(script)

                if name == "timeout":
                    status = self.run_job(job_id)
                    self.assert_resumable_failure(status)
                    self.assertEqual(len(status["errors"]), 8)
                    self.assertIn("place-view pick", status["errors"][0])
                else:
                    self.runner._run(job_id)
                    status = self.store.get_status(job_id)
                    self.assert_resumable_failure(status)
                    self.assertIn("place_view_pick/shoot-0001", status["errors"][0])
                self.assertFalse((self.store.job_dir(job_id) / "result.json").exists())
                self.assertEqual(self.server.count(DEDUP), 0)

                self.server.script[PICK] = [{"picks": []}]
                reviewed = self.server.count(REVIEW)
                self.assertEqual(self.run_job(job_id)["status"], "completed")
                self.assertEqual(self.server.count(REVIEW), reviewed)

    def test_failed_group_request_is_resumable_and_routes_nothing(self) -> None:
        job_id = self.make_job(8)
        # The first group replies and the second times out.
        self.server.script[PICK] = [{"picks": []}, "timeout"]

        with patch("server.agency_reviewer.PLACE_VIEW_MAXIMUM_CANDIDATES", 4):
            status = self.run_job(job_id)

            self.assert_resumable_failure(status)
            self.assertEqual(len(status["errors"]), 4)
            self.assertFalse((self.store.job_dir(job_id) / "result.json").exists())
            self.assertEqual(self.server.count(DEDUP), 0)

            self.server.script[PICK] = [{"picks": []}]
            self.assertEqual(self.run_job(job_id)["status"], "completed")

        # Two requests before the failure, then only the failed one again.
        self.assertEqual(self.server.count(PICK), 3)


class PromptTests(unittest.TestCase):
    @staticmethod
    def flat(prompt: str) -> str:
        return " ".join(prompt.split())

    def test_prompts_are_those_of_the_committed_version(self) -> None:
        """SHA-256 of the prompts at commit 2d301db, before the balance rules."""
        overview = _build_dedup_system_prompt(1, 2)
        # The one permitted change: a place view needn't pass the merit gate.
        accepted = "has already been accepted as a Getty candidate."
        self.assertEqual(overview.count(accepted), 1)
        prompts = {
            "review": _build_review_system_prompt({}, 75, 73),
            "second look": _build_commercial_recovery_system_prompt(82, 75),
            "duplicate overview": overview.replace(
                accepted, "has already passed hard technical and Getty-merit gates."
            ),
            "confirmation": _build_duplicate_confirmation_system_prompt(2),
        }

        self.assertEqual(
            {
                name: hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                for name, prompt in prompts.items()
            },
            {
                "review": "566db6f7546c69f97ffee8db89bf16c994041063b8d7f3ae0325e153c42ae66d",
                "second look": "4785ddb34f7405ade4f0dbe26c3df287dbd443ab915d122836dd939bddffd632",
                "duplicate overview": "8189d6021cec7ebf80cf3036e80bcf62ea8917d94ca759edb5f2f7fdc12b4daa",
                "confirmation": "53d4a7f5aa00dce43e334b244fecde6894deed6b0ad4a63eddf5396e303797b7",
            },
        )

    def test_place_view_rules(self) -> None:
        prompt = self.flat(_build_place_view_system_prompt(3))

        for text in (
            "never been there",
            "City, skyline and landmark views come first",
            "only when there is no suitable",
            "ordinary clear daytime view is fine",
            "Mood and rarity aren't needed",
            "something different",
            "clearly posed person",
            "Do not judge market demand, sales potential, popularity or fame",
            "at most 3, best first",
            "fewer, or none",
            "separate step from the general Getty eligibility review",
        ):
            self.assertIn(text, prompt)


if __name__ == "__main__":
    unittest.main()

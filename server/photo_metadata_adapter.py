from __future__ import annotations

import base64
import http.client
import json
import logging
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

import httpx
from PIL import Image

from .config import int_setting, setting
from .structured_model import (
    CONNECT_TIMEOUT_SECONDS,
    FailureCallback,
    ModelConfigurationError,
    call_structured_completion,
    read_request_timeout,
)


VALID_SELECTED_AGENCIES = {"getty", "adobe_shutterstock"}
DEFAULT_SELECTED_AGENCY = "adobe_shutterstock"
DEFAULT_AGENCY_ROUTING_THRESHOLDS = {
    "strong_getty_threshold": 88,
    "possible_getty_threshold": 73,
    "adobe_shutterstock_threshold": 58,
}
DEFAULT_LM_STUDIO_BASE_URL = str(setting("models.lm_studio_base_url", "http://localhost:1234/v1", "LM_STUDIO_BASE_URL")).strip() or "http://localhost:1234/v1"
DEFAULT_LM_STUDIO_MODEL = str(setting("models.lm_studio_model", "", "LM_STUDIO_MODEL")).strip()
DEFAULT_HYBRID_METADATA_MODEL = (
    str(setting("models.hybrid_local_model", "", "HYBRID_LOCAL_MODEL"))
    or str(setting("models.hybrid_local_metadata_model", "", "HYBRID_LOCAL_METADATA_MODEL"))
    or str(setting("models.hybrid_local_fact_model", "", "HYBRID_LOCAL_FACT_MODEL"))
    or DEFAULT_LM_STUDIO_MODEL
).strip()
DEFAULT_REQUEST_TIMEOUT_SECONDS = 180
METADATA_MAX_ATTEMPTS = 3
LOOKUP_MAX_ATTEMPTS = 2
LOOKUP_RETRY_DELAY_SECONDS = 2.0
LOOKUP_TIMEOUT_SECONDS = 8
# Wikipedia's one large request: a longer wait, and a wait when it asks for one.
WIKIPEDIA_TIMEOUT_SECONDS = 20
WIKIPEDIA_MAX_ATTEMPTS = 3
WIKIPEDIA_ARTICLE_LIMIT = 500
RETRY_AFTER_DEFAULT_SECONDS = 5.0
RETRY_AFTER_MAX_SECONDS = 30.0
WIKIPEDIA_TEXT_LIMIT = 120

# Word lists that decide whether a Wikipedia article is about something that can
# be seen in a photo, for the best-known list. Only the start of the short
# description is read, up to the first word in DESCRIPTION_BREAKS.
VISIBLE_WORDS = frozenset(
    """
    amphitheatre aqueduct aquarium arch arena basilica bay bazaar beach boulevard
    bridge building canal canyon casino castle cathedral cave cemetery chapel church
    citadel cliff dam fort fortification fortress forest fountain gallery garden gate
    glacier gorge harbor harbour hill hotel island lake library lighthouse mansion
    marina market mausoleum memorial monastery monument mosque mountain museum
    obelisk pagoda palace park peak pier plaza promenade pyramid river ruins
    sculpture shrine skyscraper square stadium statue synagogue temple theater
    theatre tomb tower valley villa volcano wall waterfall waterfront wheel zoo
    """.split()
)
VISIBLE_PHRASES = ("old town", "old city", "historic centre", "historic center", "opera house", "arts centre", "arts center", "concert hall", "archaeological site")
HIDDEN_WORDS = frozenset(
    """
    academy attack band battle bombing club college company corporation demolished
    festival institute league massacre metro organisation organization school siege
    station subway team university
    """.split()
)
DESCRIPTION_BREAKS = re.compile(r"\b(?:in|on|near|at|over|across|to|for|by|that|which)\b")
# Wikipedia coordinate types: never a subject, or a natural feature without more words.
HIDDEN_TYPES = frozenset({"adm1st", "adm2nd", "adm3rd", "airport", "country", "edu", "event", "railwaystation", "satellite"})
NATURAL_TYPES = frozenset({"forest", "glacier", "isle", "mountain", "pass", "river", "waterbody"})

_T = TypeVar("_T")

LandmarkSink = Callable[[dict[str, list[str]]], None]
_landmark_sink: ContextVar[LandmarkSink | None] = ContextVar("landmark_sink", default=None)


@contextmanager
def receive_landmark_lists(sink: LandmarkSink) -> Iterator[None]:
    """Give `sink` the landmark lists of each prompt built inside this block."""
    token = _landmark_sink.set(sink)
    try:
        yield
    finally:
        _landmark_sink.reset(token)


class LocationLookupError(RuntimeError):
    """Raised when a location service gives no usable answer.

    The message must not contain coordinates or the request URL.
    """

    def __init__(self, service: str, reason: str) -> None:
        super().__init__(f"Location lookup failed ({service}): {reason}")


class MissingGpsError(ValueError):
    """Raised when a preview has no readable GPS position."""


class UnreadablePreviewError(ValueError):
    """Raised when a preview image can't be read."""


DEFAULT_CLOUD_PROVIDER = str(setting("models.fallback_provider", "gemini", "PHOTO_METADATA_FALLBACK_PROVIDER")).strip().lower()
ALLOW_CLOUD_FALLBACK = str(setting("models.allow_cloud_fallback", False, "PHOTO_METADATA_ALLOW_CLOUD_FALLBACK")).strip().lower() in ("1", "true", "yes", "on")
GEMINI_MODEL_NAME = str(setting("models.gemini_model", "gemini-3-flash-preview", "GEMINI_MODEL")).strip()
OPENAI_MODEL_NAME = str(setting("models.openai_model", "gpt-5.4-mini", "OPENAI_METADATA_MODEL")).strip()
NOMINATIM_REVERSE_URL = str(setting("geocoding.reverse_url", "https://nominatim.openstreetmap.org/reverse", "PHOTO_METADATA_REVERSE_GEOCODER_URL")).strip()
NOMINATIM_USER_AGENT = str(setting("geocoding.user_agent", "PhotoMetadataTool/1.0", "PHOTO_METADATA_GEOCODER_USER_AGENT")).strip() or "PhotoMetadataTool/1.0"
WIKIPEDIA_GEOSEARCH_URL = str(setting("geocoding.wikipedia_geosearch_url", "https://en.wikipedia.org/w/api.php", "PHOTO_METADATA_WIKIPEDIA_GEOSEARCH_URL")).strip()

_reverse_geocode_cache: dict[tuple[float, float], dict] = {}
_wikipedia_geosearch_cache: dict[tuple[float, float], list[dict]] = {}


def generate_metadata_for_image(
    image_path: str,
    original_filename: str,
    diagnostics: FailureCallback | None = None,
) -> dict:
    """Generate Lightroom-ready stock metadata using the configured hybrid model path."""
    path = Path(image_path)
    agency_style = str(setting("metadata.agency_style", "generic", "PHOTO_METADATA_AGENCY_STYLE")).strip()
    thresholds = normalize_agency_routing_thresholds(
        setting("metadata.agency_routing_thresholds", DEFAULT_AGENCY_ROUTING_THRESHOLDS)
    )
    _require_readable_preview(path)
    date_str = _extract_date_created_from_image(path)
    gps_lat, gps_lon = _extract_gps_from_image(path)
    if gps_lat is None or gps_lon is None:
        raise MissingGpsError(
            "GPS latitude and longitude are required for the hybrid metadata path. "
            "The exported preview JPEG has no readable GPS EXIF."
        )

    logs: list[str] = []
    log = logs.append
    base_folder = path.parent

    # Hybrid path: local/primary first, then configured cloud fallback.
    local_model = DEFAULT_HYBRID_METADATA_MODEL
    local_error: Exception
    if local_model:
        # An invalid timeout is rejected here, before any request is sent.
        timeout_seconds = read_request_timeout(
            "models.request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT_SECONDS
        )
        try:
            client = create_lm_studio_client(DEFAULT_LM_STUDIO_BASE_URL, timeout_seconds)
            result, reported_model = call_hybrid_local_lm_for_metadata(
                client=client,
                metadata_model=local_model,
                image_path=path,
                base_folder=base_folder,
                gps_lat=gps_lat,
                gps_lon=gps_lon,
                date_str=date_str,
                agency_style=agency_style,
                agency_routing_thresholds=thresholds,
                log_func=log,
                diagnostics=diagnostics,
            )
            return _to_api_response(
                result,
                date_str,
                "ok_hybrid_local_lm",
                [f"model={reported_model or 'not reported by the model server'}", *logs[-4:]],
            )
        except LocationLookupError:
            # Not a model failure: no cloud fallback.
            raise
        except Exception as exc:
            local_error = exc
            log(f"Hybrid local path exception: {type(exc).__name__}: {exc}.")
    else:
        local_error = ModelConfigurationError("Hybrid local metadata model id is empty.")
        log("Hybrid local metadata model is not configured.")

    if not ALLOW_CLOUD_FALLBACK:
        raise local_error

    try:
        result, status, raw, retries = call_configured_cloud_fallback(
            image_path=path,
            base_folder=base_folder,
            gps_lat=gps_lat,
            gps_lon=gps_lon,
            date_str=date_str,
            agency_style=agency_style,
            agency_routing_thresholds=thresholds,
            log_func=log,
        )
    except Exception as exc:
        raise local_error from exc
    if status.startswith("ok_") and result is not None:
        if retries:
            log(f"Cloud fallback JSON retries used: {retries}")
        return _to_api_response(result, date_str, status, logs[-4:])
    # Report the local failure type; the cloud failure stays in the traceback.
    raise local_error from RuntimeError(f"Cloud fallback failed: {status}. {raw}")


def _require_readable_preview(image_path: Path) -> None:
    try:
        with Image.open(image_path) as image:
            image.load()
    except Exception as exc:
        raise UnreadablePreviewError("The exported preview can't be read.") from exc


def _to_api_response(result: "MetadataResult", date_str: str, status: str, notes: list[str]) -> dict:
    description = _build_final_description(result, date_str)
    selected_agency = normalize_selected_agency(result.selected_agency)
    agency_instruction = f"agency:{selected_agency}"
    if selected_agency == "getty":
        agency_instruction = "agency:getty_editorial" if result.editorial else "agency:getty_commercial"
    elif result.editorial and selected_agency == "adobe_shutterstock":
        agency_instruction = "agency:shutterstock_editorial"
    return {
        "title": result.title.strip(),
        "description": description.strip(),
        "keywords": [item.strip() for item in result.keywords.split(",") if item.strip()],
        "agency_instruction": agency_instruction,
        "editorial": bool(result.editorial),
        "commercial": not bool(result.editorial),
        "reason": f"{status}; {' | '.join(notes)}"[:500],
    }


def _build_final_description(data: "MetadataResult", date_str: str) -> str:
    base_desc = data.description.rstrip(" .,")
    ai_loc = ", ".join([part for part in (data.city.strip(), data.country.strip()) if part])
    if data.editorial:
        if ai_loc and date_str:
            return f"{base_desc}. {ai_loc} - {date_str}"
        if ai_loc:
            return f"{base_desc}. {ai_loc}"
        if date_str:
            return f"{base_desc}. {date_str}"
        return base_desc
    return f"{base_desc}. {ai_loc}" if ai_loc else base_desc


def _extract_gps_from_image(image_path: Path) -> tuple[float | None, float | None]:
    try:
        with Image.open(image_path) as image:
            exif = image.getexif()
            gps_info = exif.get_ifd(0x8825)
    except Exception:
        return None, None
    if not gps_info:
        return None, None

    lat = _exif_gps_value_to_decimal(gps_info.get(2), gps_info.get(1))
    lon = _exif_gps_value_to_decimal(gps_info.get(4), gps_info.get(3))
    if lat is None or lon is None:
        return None, None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None, None


def _exif_gps_value_to_decimal(value, ref) -> float | None:
    if not value:
        return None
    try:
        degrees = _ratio_to_float(value[0])
        minutes = _ratio_to_float(value[1])
        seconds = _ratio_to_float(value[2])
    except (TypeError, IndexError, ZeroDivisionError):
        return None
    decimal = degrees + minutes / 60.0 + seconds / 3600.0
    if str(ref or "").upper() in ("S", "W"):
        decimal *= -1
    return decimal


def _ratio_to_float(value) -> float:
    numerator = getattr(value, "numerator", None)
    denominator = getattr(value, "denominator", None)
    if numerator is not None and denominator is not None:
        return float(numerator) / float(denominator)
    if isinstance(value, tuple) and len(value) == 2:
        return float(value[0]) / float(value[1])
    return float(value)


def _format_context_date(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    normalized = re.sub(r"\.\d{1,6}\b", "", raw)
    iso_match = re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", normalized)
    if iso_match:
        try:
            return datetime.fromisoformat(iso_match.group(0).replace(" ", "T")).strftime("%B %d, %Y")
        except ValueError:
            pass
    for fmt in (
        "%Y:%m:%d %H:%M:%S",
        "%Y-%m-%d",
        "%d-%b-%y %I:%M:%S %p",
        "%d-%b-%Y %I:%M:%S %p",
        "%b %d, %Y",
        "%B %d, %Y",
    ):
        try:
            return datetime.strptime(_date_prefix_for_format(normalized, fmt), fmt).strftime("%B %d, %Y")
        except ValueError:
            continue
    return raw


def _date_prefix_for_format(value: str, fmt: str) -> str:
    lengths = {
        "%Y:%m:%d %H:%M:%S": 19,
        "%Y-%m-%d": 10,
        "%d-%b-%y %I:%M:%S %p": 21,
        "%d-%b-%Y %I:%M:%S %p": 23,
    }
    length = lengths.get(fmt)
    return value[:length] if length else value


def _extract_date_created_from_image(image_path: Path) -> str:
    xmp_date = _extract_xmp_date_created(image_path)
    if xmp_date:
        return xmp_date
    try:
        with Image.open(image_path) as image:
            exif = image.getexif()
            for tag in (36867, 36868, 306):
                formatted = _format_context_date(exif.get(tag))
                if formatted:
                    return formatted
    except Exception:
        return ""
    return ""


def _extract_xmp_date_created(image_path: Path) -> str:
    try:
        text = image_path.read_bytes().decode("utf-8", errors="ignore")
    except OSError:
        return ""
    patterns = (
        r"<photoshop:DateCreated>(.*?)</photoshop:DateCreated>",
        r'photoshop:DateCreated=["\'](.*?)["\']',
        r"<xmp:CreateDate>(.*?)</xmp:CreateDate>",
        r'xmp:CreateDate=["\'](.*?)["\']',
        r"<exif:DateTimeOriginal>(.*?)</exif:DateTimeOriginal>",
        r'exif:DateTimeOriginal=["\'](.*?)["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if not match:
            continue
        formatted = _format_context_date(match.group(1).strip())
        if formatted:
            return formatted
    return ""


def create_lm_studio_client(base_url: str, timeout_seconds: float):
    from openai import OpenAI

    api_key = str(setting("models.lm_studio_api_key", "lm-studio", "LM_STUDIO_API_KEY")).strip() or "lm-studio"
    try:
        return OpenAI(
            base_url=normalize_lm_studio_base_url(base_url),
            api_key=api_key,
            timeout=httpx.Timeout(timeout_seconds, connect=CONNECT_TIMEOUT_SECONDS),
            max_retries=0,
        )
    except httpx.InvalidURL as exc:
        raise ModelConfigurationError(f"Invalid LM Studio base URL: {exc}") from exc


def normalize_lm_studio_base_url(base_url: str) -> str:
    value = (base_url or DEFAULT_LM_STUDIO_BASE_URL).strip().rstrip("/")
    if not value:
        raise ModelConfigurationError("LM Studio base URL is empty.")
    if not value.endswith("/v1"):
        value = f"{value}/v1"
    return value


def create_resized_jpeg(source_path: Path, base_folder: Path) -> Path:
    resize_folder = base_folder / "_resized_for_ai"
    resize_folder.mkdir(exist_ok=True)
    out_path = resize_folder / (source_path.stem + "_1200.jpg")
    with Image.open(source_path) as img:
        img = img.convert("RGB")
        w, h = img.size
        max_side = max(w, h)
        if max_side > 1200:
            scale = 1200 / float(max_side)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        img.save(out_path, "JPEG", quality=90)
    return out_path


def encode_image_to_base64(image_path: Path) -> str:
    return base64.b64encode(image_path.read_bytes()).decode("utf-8")


def format_gps_for_prompt(lat: float, lon: float) -> str:
    return f"{lat:.6f}, {lon:.6f}"


def normalize_agency_routing_thresholds(agency_routing_thresholds=None) -> dict:
    thresholds = DEFAULT_AGENCY_ROUTING_THRESHOLDS.copy()
    if isinstance(agency_routing_thresholds, dict):
        for key, default_value in DEFAULT_AGENCY_ROUTING_THRESHOLDS.items():
            try:
                thresholds[key] = int(agency_routing_thresholds.get(key, default_value))
            except (TypeError, ValueError):
                thresholds[key] = default_value
    strong = thresholds["strong_getty_threshold"]
    possible = thresholds["possible_getty_threshold"]
    adobe = thresholds["adobe_shutterstock_threshold"]
    if not (0 <= adobe <= 100 and 0 <= possible <= 100 and 0 <= strong <= 100 and strong > possible > adobe):
        return DEFAULT_AGENCY_ROUTING_THRESHOLDS.copy()
    return thresholds


def build_common_style_rules() -> str:
    return """
GENERAL STYLE RULES:
- Write all returned metadata in English only, including title, description, keywords, city, and country.
- Use English names for places and landmarks when an English name is available.
- Write factual, concise, professional stock-photo metadata.
- Describe only visible content in a factual, non-promotional way.
- Do not use phrases like "in this image".
""".strip()


def agency_rules(agency_style: str) -> str:
    style = agency_style.lower()
    if style == "getty":
        keyword_rule = "20 to 30 keywords"
        title_rule = "Sentence case. Maximum 120 characters."
    elif style == "shutterstock":
        keyword_rule = "40 to 60 keywords"
        title_rule = "Descriptive and commercially useful."
    elif style == "adobe":
        keyword_rule = "10 to 25 keywords"
        title_rule = "Clean, simple, and descriptive."
    else:
        keyword_rule = "15 to 30 keywords"
        title_rule = "Clean and descriptive."
    return f"""
AGENCY STYLE:
TITLE:
- {title_rule}
- Start with the main visible subject.
- Location may appear naturally inside the title, but not at the beginning or end.
- Do not include dates.

DESCRIPTION:
- 1 to 3 factual sentences.
- Describe only visible content.
- Location may appear naturally inside the description when relevant, but not at the beginning or end.
- Do not include dates.

KEYWORDS:
- {keyword_rule}.
- Return as an array of strings.
- Lowercase.
- No duplicates.
- No dates.
- Include relevant subject terms, scene terms, and location or landmark terms when known.
""".strip()


def build_common_editorial_rules() -> str:
    return """
EDITORIAL FLAG:
- Set "editorial" to true only if the image visibly shows any identifiable human figure/person, including people seen from behind, side view, partially visible, small but clearly visible, or not facing the camera; OR if it shows brands, logos, trademarks, product packaging, signage, event signage, sports uniforms or teams, license plates, or other personal identifiers.
- Do not set "editorial" to true based only on GPS data, city/country names, or landmark identification.
- Use false for generic commercial subjects with no visible editorial trigger, including flowers, plants, landscapes, gardens, nature, textures, food, objects, and non-branded architecture.
- If a human figure or logo is visible, that is a clear editorial trigger.
""".strip()


def build_common_agency_selection_rules(agency_routing_thresholds=None) -> str:
    return """
AGENCY SELECTION:
Evaluate the image for stock agency routing based on:
- Technical Excellence: sharpness, exposure, clean processing, professional optics.
- Rarity & Access: difficult access, rare conditions, unusual timing, temporary scenes, or uncommon viewpoints.
- Authentic Story: candid human activity, documentary value, emotional/contextual storytelling.
- Atmospheric / Cinematic Distinctiveness: mood, light, weather, solitude, night atmosphere, environmental tension, or visual emotion.
- Visual Interpretation & Memorability: distinctive composition, graphic strength, unusual visual treatment, or imagery likely to stand out among many similar images.
- Commercial Utility: buyer usefulness, but commercial value alone is NOT enough for Getty.
- Visual Differentiation: whether the visible treatment is distinctive rather than a routine, generic, or easily repeated stock-style view.
- Landmark / Location Significance: whether supplied location context and visible evidence identify a recognizable or important landmark or location, and whether the image presents it distinctively.

Return selected_agency as exactly one of:
- getty
- adobe_shutterstock

Decision Rules:
- getty: Image must be technically usable, properly exposed, and reasonably sharp AND pass at least ONE Getty eligibility gate:
  A) less routine or less easily repeated due to conditions, timing, access, or viewpoint;
  B) strong authentic candid human/documentary story;
  C) clear atmospheric, cinematic, environmental, or visual distinctiveness.
  D) a recognizable or important landmark or location presented with distinctive composition, conditions, timing, access, context, or visual interpretation.
- adobe_shutterstock: technically clean but repeatable/generic images, normal travel scenes, ordinary architecture, birds, landmarks, landscapes, objects, and other common subjects without a distinctive documentary, atmospheric, visual, or emotional edge.

POSED vs CANDID PEOPLE RULE (HARD OVERRIDE):
Determine whether people in the image are CANDID or POSED based only on visible behavior.

CANDID:
- not looking at camera
- engaged in natural activity
- unaware of the photographer
- part of a wider observed scene, not arranged as the main posed subject

POSED:
- facing or looking at the camera
- smiling for the camera or clearly aware
- standing still as the main subject
- portrait-style composition or intentional posing

HARD RULE:
- If the image contains ANY clearly posed person, selected_agency MUST be adobe_shutterstock.
- This rule overrides ALL other conditions.
- If people are candid, continue normal evaluation.
- Candid people only remove the posed-person block.
- Do NOT select getty merely because people are candid.
- Mere human presence is not story.

CANDID PEOPLE ARE NOT AUTOMATICALLY GETTY:
- Candid people must create a strong documentary/story moment, emotional tension, cultural significance, unusual activity, or clear editorial context.
- Ordinary tourists, diners, walkers, shoppers, passengers, beachgoers, or people casually present in a scene usually route to adobe_shutterstock.
- Environmental people used only for scale or atmosphere are usually adobe_shutterstock unless the full scene is exceptional.
- A candid person only supports Getty when their activity or placement makes the image meaningfully stronger than the same scene without them.

Internal Decision Tests:
1. Recreation Test:
   Could a talented traveler with a modern smartphone easily recreate BOTH the subject and the visual impact of this image tomorrow from a public location?
   - If yes, apply a moderate penalty.
   - If no, Getty eligibility is strengthened.
   - Exceptional composition, atmosphere, timing, weather, access, or storytelling can offset this penalty.

2. Subject vs Interpretation Test:
   - Subject Documentation: the image mainly records what a place, object, animal, building, or landscape looks like.
   - Distinctive Interpretation: the image adds unusual light, atmosphere, visual tension, graphic composition, emotional impact, rare timing, or compelling context.
   Images that primarily document a subject lean toward adobe_shutterstock.
   Images that provide a distinctive interpretation may qualify for Getty even without a human story.

3. Atmosphere Test:
   Does the image create a strong mood or cinematic/environmental feeling beyond simple documentation?
   Examples: fog, storm light, night streets, solitude, unusual shadows, rare weather, emotional quietness, dramatic natural conditions.
   If yes, Getty may be considered even without people.

4. Human Story Gate:
   To pass the Getty human-story gate, answer YES to this:
   'Would the image still be editorially meaningful if the location were unknown?'
   If no, route to adobe_shutterstock unless rarity/access or atmosphere gate is very strong.

5. Visual Memorability Test:
   Would an experienced photo editor remember this image after viewing 100 similar images?
   If yes, Getty eligibility increases.
   If no, adobe_shutterstock becomes more likely.

6. Landmark / Location Significance Test:
   Does the supplied location context and visible image evidence identify a recognizable or important landmark or location?
   - Use only supplied reverse-geocode information, supplied nearby candidates, and visible evidence.
   - Do not invent or assume a landmark from visual similarity alone.
   - Distinctive conditions, composition, timing, access, context, or interpretation strengthen Getty eligibility.
   - A routine view may qualify for Getty when its composition, light, atmosphere, context, or buyer usefulness is clearly above ordinary.

Important Constraints:
- Technical quality is required for Getty but is never sufficient by itself.
- Commercial value is useful but is never sufficient by itself.
- Location, GPS, city, country, or famous landmark status must not drive Getty selection by itself.
- Do not estimate current market demand, sales potential, search trends, popularity, or the current contents of any stock library.
- A recognizable landmark or location must also provide distinctive interpretation, unusual conditions, valuable context, rare timing, access, or difficult-to-repeat coverage.
- Generic images default to adobe_shutterstock, but attainable subjects may qualify for Getty when their visual treatment is notably distinctive.
- No-people images may still be Getty if they have exceptional atmosphere, rare timing, difficult access, strong environmental storytelling, or distinctive visual interpretation.
- People images should not automatically become Getty. Candid people only matter if they create story, context, or emotional/documentary value.
- Ordinary candid people in common travel scenes usually remain adobe_shutterstock.
""".strip()


def build_common_output_rules() -> str:
    return """
OUTPUT RULES:
- Return only valid JSON.
- No markdown.
- No backticks.
- No explanation.
- No text before or after the JSON.
- Fill every key.
- "keywords" must be an array of lowercase strings.
- "selected_agency" must be exactly "getty" or "adobe_shutterstock".

JSON SCHEMA:
{
  "title": "string",
  "description": "string",
  "keywords": ["keyword"],
  "editorial": true,
  "city": "string",
  "country": "string",
  "selected_agency": "getty"
}
""".strip()


def build_hybrid_local_llm_system_prompt(agency_style: str, agency_routing_thresholds=None) -> str:
    return f"""
You are a professional stock photography metadata editor.

Treat each request independently and ignore any previous tasks.

{build_common_style_rules()}

{agency_rules(agency_style)}

LOCATION RULES:
- Use reverse geocode as the source of truth for country, city, and area.
- You may use nearby candidates in the title, description, and keywords only if the candidate is clearly visible, obviously the place/landmark, or describes the broad visible setting.
- If no candidate is visually supported, use only the reverse geocode location.
- A candidate's distance and short description help to check whether it matches what is visible.
- When several similar buildings could match, name none unless sure.
- Do not invent city, country, area, landmark, or place names.
- If reverse geocode is unavailable, keep location wording conservative and return empty city/country strings when uncertain.

{build_common_editorial_rules()}

{build_common_agency_selection_rules(agency_routing_thresholds)}

{build_common_output_rules()}
""".strip()


def build_cloud_system_prompt(agency_style: str, agency_routing_thresholds=None) -> str:
    return f"""
You are a professional stock photography metadata editor.

{build_common_style_rules()}

{agency_rules(agency_style)}

LOCATION RESOLUTION RULES:
- If GPS coordinates are provided, they are the only source of truth for location.
- Determine location from GPS first.
- Do not override GPS-derived location based on visual appearance.
- Visual recognition may help describe the scene, but must not replace GPS-based location.
- Convert GPS into a well-known, commonly recognized place name suitable for stock photography.
- Avoid obscure villages, districts, or administrative labels.
- Never name a city, landmark, or place that contradicts the GPS-derived location.
- If city or country is uncertain, return empty strings rather than guessing.

LANDMARK RULES:
- Identify specific landmarks, mountains, buildings, bridges, temples, skylines, or famous places only when reasonably confident.
- If not confident, describe the subject generically and do not invent a landmark.
- Any landmark name must remain consistent with GPS-derived location.

{build_common_editorial_rules()}

{build_common_agency_selection_rules(agency_routing_thresholds)}

{build_common_output_rules()}
""".strip()


def build_common_user_prompt(gps_str: str, date_str: str) -> str:
    return f"""
INPUT CONTEXT:
GPS coordinates (WGS84): {gps_str}
Capture date (context only; do not include in title or description): {date_str or "Unknown"}

TASK:
1) Use the image and GPS coordinates to determine the best matching city and country.
2) Return the city and country in the JSON output.
3) If city or country is uncertain, return empty strings rather than guessing.
4) Return selected_agency using the agency selection rules.

IMPORTANT APP BEHAVIOR:
- The app may append city and country to the final description when available.
- If the image is editorial, the app may also append the capture date.
- Do not append "location - date" yourself.
""".strip()


def _build_hybrid_single_call_prompt(gps_str: str, date_str: str, geocoder_result: dict, landmark_lists: dict[str, list[str]]) -> str:
    context = {
        "gps_coordinates_wgs84": gps_str,
        "capture_date": date_str or "",
        "reverse_geocode_source_of_truth": {
            "provider": geocoder_result.get("provider", ""),
            "status": geocoder_result.get("status", ""),
            "display_name": geocoder_result.get("display_name", ""),
            "name": geocoder_result.get("name", ""),
            "type": geocoder_result.get("type", ""),
            "category": geocoder_result.get("category", ""),
            "city": geocoder_result.get("city", ""),
            "state": geocoder_result.get("state", ""),
            "country": geocoder_result.get("country", ""),
            "country_code": geocoder_result.get("country_code", ""),
            "address": geocoder_result.get("address", {}),
            "nearby_places": geocoder_result.get("nearby_places", []),
            "nearest_well_known_location": geocoder_result.get("nearest_well_known_location", ""),
            "error": geocoder_result.get("error", ""),
        },
        "nearby_candidates_nearest": landmark_lists["nearest"],
        "nearby_candidates_best_known": landmark_lists["best_known"],
    }
    return f"""
Generate polished stock-photo metadata from the image and supplied location context.
All returned metadata must be written in English only, including title, description, keywords, city, and country.

INPUT CONTEXT:
{json.dumps(context, ensure_ascii=False, indent=2)}

LOCATION RULES:
- Use reverse geocode as the source of truth for country, city, and area.
- You may use nearby candidates only if clearly visually supported.
- If no candidate is visually supported, use only the reverse geocode location.
- Each nearby candidate is written as: name | distance in km | short description.
- A candidate's distance and short description help to check whether it matches what is visible.
- When several similar buildings could match, name none unless sure.

TASK:
1. Describe only visible image content.
2. Return city and country from reverse geocode when available.
3. Return selected_agency using the agency selection rules.
4. Do not append "location - date" yourself.

Return only valid JSON with this exact schema:
{{
  "title": "string",
  "description": "string",
  "keywords": ["keyword"],
  "editorial": true,
  "city": "string",
  "country": "string",
  "selected_agency": "getty"
}}
""".strip()


def _local_metadata_response_format() -> dict:
    text = {"type": "string"}
    properties = {
        "title": text,
        "description": text,
        "keywords": {"type": "array", "items": text},
        "editorial": {"type": "boolean"},
        "city": text,
        "country": text,
        "selected_agency": {"type": "string", "enum": ["getty", "adobe_shutterstock"]},
    }
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "photo_metadata",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            },
        },
    }


def _parse_local_metadata(data: dict) -> "MetadataResult":
    """Validate a local reply; the schema alone isn't relied on."""
    result = MetadataResult.from_model_data(data)
    for key in ("title", "description"):
        if not isinstance(data[key], str) or not getattr(result, key):
            raise ValueError(f"'{key}' must be a non-blank string")
    if not result.keywords:
        raise ValueError("'keywords' must contain at least one non-blank keyword")
    if data.get("selected_agency") not in VALID_SELECTED_AGENCIES:
        raise ValueError("'selected_agency' must be 'getty' or 'adobe_shutterstock'")
    return result


def call_hybrid_local_lm_for_metadata(client, metadata_model: str, image_path: Path, base_folder: Path, gps_lat: float, gps_lon: float, date_str: str, agency_style: str, agency_routing_thresholds=None, log_func=None, diagnostics: FailureCallback | None = None) -> tuple["MetadataResult", str | None]:
    """Return the validated metadata and the model name the server reported."""
    if log_func:
        log_func("Hybrid Local LM: preparing image.")
    resized_path = create_resized_jpeg(image_path, base_folder)
    b64 = encode_image_to_base64(resized_path)
    gps_str = format_gps_for_prompt(gps_lat, gps_lon)
    geocoder_result = _reverse_geocode_gps(gps_lat, gps_lon, log_func=log_func)
    articles = _fetch_wikipedia_nearby_candidates(gps_lat, gps_lon, log_func=log_func)
    landmark_lists = _landmark_lists(articles)
    system_text = build_hybrid_local_llm_system_prompt(agency_style, agency_routing_thresholds)
    user_text = _build_hybrid_single_call_prompt(gps_str, date_str, geocoder_result, landmark_lists)
    sink = _landmark_sink.get()
    if sink:
        sink(landmark_lists)

    reported: list[str | None] = []
    result = call_structured_completion(
        client=client,
        model=metadata_model,
        messages=[
            {"role": "system", "content": system_text},
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    {"type": "text", "text": user_text},
                ],
            },
        ],
        response_format=_local_metadata_response_format(),
        parser=_parse_local_metadata,
        task="metadata",
        max_attempts=METADATA_MAX_ATTEMPTS,
        on_failure=diagnostics,
        on_model=reported.append,
    )
    return result, reported[0]


def call_configured_cloud_fallback(image_path: Path, base_folder: Path, gps_lat: float, gps_lon: float, date_str: str, agency_style: str, agency_routing_thresholds=None, log_func=None):
    provider = DEFAULT_CLOUD_PROVIDER
    if provider == "openai":
        return call_openai_for_metadata(image_path, base_folder, gps_lat, gps_lon, date_str, agency_style, agency_routing_thresholds, log_func)
    return call_gemini_for_metadata(image_path, base_folder, gps_lat, gps_lon, date_str, agency_style, agency_routing_thresholds, log_func)


def call_openai_for_metadata(image_path: Path, base_folder: Path, gps_lat: float, gps_lon: float, date_str: str, agency_style: str, agency_routing_thresholds=None, log_func=None):
    from openai import OpenAI

    api_key = str(setting("models.openai_api_key", "", "OPENAI_API_KEY")).strip()
    if not api_key:
        return None, "openai_api_key_missing", "OPENAI_API_KEY environment variable is not set.", 0
    resized_path = create_resized_jpeg(image_path, base_folder)
    b64 = encode_image_to_base64(resized_path)
    gps_str = format_gps_for_prompt(gps_lat, gps_lon)
    try:
        response = OpenAI(api_key=api_key).chat.completions.create(
            model=OPENAI_MODEL_NAME,
            messages=[
                {"role": "system", "content": build_cloud_system_prompt(agency_style, agency_routing_thresholds)},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": build_common_user_prompt(gps_str, date_str)},
                    ],
                },
            ],
            max_completion_tokens=1000,
        )
        raw = response.choices[0].message.content
        data, cleaned = _extract_cloud_json_from_text(raw)
        return MetadataResult.from_model_data(data), "ok_openai", cleaned, 0
    except Exception as exc:
        return None, f"openai_error_{type(exc).__name__}", str(exc), 0


def call_gemini_for_metadata(image_path: Path, base_folder: Path, gps_lat: float, gps_lon: float, date_str: str, agency_style: str, agency_routing_thresholds=None, log_func=None, max_json_retries: int = 2):
    api_key = str(setting("models.gemini_api_key", "", "GEMINI_API_KEY")).strip()
    if not api_key:
        return None, "gemini_api_key_missing", "GEMINI_API_KEY environment variable is not set.", 0
    try:
        from google import genai
        from google.genai import types
    except Exception as exc:
        return None, "gemini_dependency_missing", str(exc), 0

    client = genai.Client(api_key=api_key)
    resized_path = create_resized_jpeg(image_path, base_folder)
    image_bytes = resized_path.read_bytes()
    gps_str = format_gps_for_prompt(gps_lat, gps_lon)
    combined_prompt = f"{build_cloud_system_prompt(agency_style, agency_routing_thresholds)}\n\n{build_common_user_prompt(gps_str, date_str)}"
    last_raw = ""
    retries_used = 0
    for attempt in range(1, max_json_retries + 2):
        try:
            contents = [
                combined_prompt,
                types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
            ] if attempt == 1 else [build_gemini_repair_prompt(_clean_model_text(last_raw))]
            response = client.models.generate_content(
                model=GEMINI_MODEL_NAME,
                contents=contents,
                config=types.GenerateContentConfig(max_output_tokens=2000, response_mime_type="application/json"),
            )
            last_raw = response.text
            data, cleaned = _extract_cloud_json_from_text(last_raw)
            return MetadataResult.from_model_data(data), "ok_gemini", cleaned, retries_used
        except Exception as exc:
            if attempt <= max_json_retries:
                retries_used += 1
                time.sleep(4.0)
                continue
            return None, f"gemini_error_{type(exc).__name__}", last_raw or str(exc), retries_used
    return None, "gemini_json_error", last_raw, retries_used


def build_gemini_repair_prompt(previous_response: str) -> str:
    return f"""
Your previous response did not match the required JSON schema.
Return the same result again, but as one valid JSON object only.
No markdown, no backticks, no explanation, and include every required key.
Previous response:
{previous_response}
""".strip()


def _env_int(name: str, default: int) -> int:
    try:
        config_path = {
            "PHOTO_METADATA_WIKIPEDIA_RADIUS_METERS": "geocoding.wikipedia_radius_meters",
            "PHOTO_METADATA_WIKIPEDIA_LIMIT": "geocoding.wikipedia_limit",
        }.get(name, "")
        if config_path:
            return int_setting(config_path, default, name)
        return int(os.environ.get(name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def _retry_after_seconds(headers: Any) -> float:
    """The wait a `Retry-After` header asks for: seconds or an HTTP date."""
    value = str((headers.get("Retry-After") if headers else "") or "").strip()
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        until = parsedate_to_datetime(value)
        return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return RETRY_AFTER_DEFAULT_SECONDS


def _lookup_json(service: str, url: str, headers: dict, parse: Callable[[Any], _T], log_func=None, timeout: float = LOOKUP_TIMEOUT_SECONDS, wait_when_throttled: bool = False) -> _T:
    """Return the parsed reply of a location service, or raise LocationLookupError.

    `parse` raises for a reply that can't be used. A failure is tried once more.
    With `wait_when_throttled`, HTTP 429 is also tried again after the wait the
    service asks for, up to WIKIPEDIA_MAX_ATTEMPTS requests in all.
    """
    try:
        request = urllib.request.Request(url, headers=headers)
    except ValueError:
        # The original message would repeat the URL.
        raise LocationLookupError(service, "invalid service address") from None
    max_attempts = WIKIPEDIA_MAX_ATTEMPTS if wait_when_throttled else LOOKUP_MAX_ATTEMPTS
    failures = 0  # Failures other than a wait that was asked for.
    for attempt in range(1, max_attempts + 1):
        retry = True
        throttled = False
        delay = LOOKUP_RETRY_DELAY_SECONDS
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            reason = f"HTTP {exc.code}"
            retry = exc.code >= 500
            if exc.code == 429 and wait_when_throttled:
                throttled = True
                delay = _retry_after_seconds(exc.headers)
                retry = delay <= RETRY_AFTER_MAX_SECONDS
        except (OSError, http.client.HTTPException) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            reason = "timed out" if isinstance(cause, TimeoutError) else "connection error"
        else:
            try:
                return parse(json.loads(body.decode("utf-8", errors="replace")))
            except (ValueError, TypeError, AttributeError):
                reason = "unusable reply"
        if log_func:
            log_func(f"{service} lookup attempt {attempt} failed: {reason}")
        if not throttled:
            failures += 1
            retry = retry and failures < LOOKUP_MAX_ATTEMPTS
        if not retry or attempt == max_attempts:
            break
        time.sleep(delay)
    raise LocationLookupError(service, reason)


def _reverse_geocode_gps(gps_lat: float, gps_lon: float, log_func=None) -> dict:
    key = (round(float(gps_lat), 6), round(float(gps_lon), 6))
    if key in _reverse_geocode_cache:
        return _reverse_geocode_cache[key]
    result = {
        "provider": "nominatim",
        "status": "not_run",
        "lat": key[0],
        "lon": key[1],
        "display_name": "",
        "name": "",
        "type": "",
        "category": "",
        "city": "",
        "state": "",
        "country": "",
        "country_code": "",
        "address": {},
        "nearby_places": [],
        "nearest_well_known_location": "",
        "error": "",
    }
    if not NOMINATIM_REVERSE_URL:
        result["status"] = "disabled"
        _reverse_geocode_cache[key] = result
        return result
    params = urllib.parse.urlencode(
        {
            "format": "jsonv2",
            "lat": f"{gps_lat:.6f}",
            "lon": f"{gps_lon:.6f}",
            "zoom": "18",
            "addressdetails": "1",
            "namedetails": "1",
            "extratags": "1",
            "accept-language": "en",
        }
    )

    def parse(data: Any) -> dict:
        if not isinstance(data, dict) or ("error" in data and data["error"] != "Unable to geocode"):
            raise ValueError("unusable Nominatim reply")
        address = data.get("address")
        address = address if isinstance(address, dict) else {}
        city = normalize_english_ascii_text(_first_nonempty(address, ["city", "town", "village", "municipality", "hamlet", "suburb", "county", "state_district", "state"]))
        country = normalize_english_ascii_text(address.get("country", ""))
        nearest = normalize_english_ascii_text(_first_nonempty(address, ["city", "town", "village", "municipality", "hamlet", "county", "state"]) or data.get("name", ""))
        if nearest and country and country.lower() not in nearest.lower():
            nearest = f"{nearest}, {country}"
        result.update(
            {
                "status": "ok",
                "display_name": normalize_english_ascii_text(data.get("display_name", "")),
                "name": normalize_english_ascii_text(data.get("name", "")),
                "type": str(data.get("type", "")).strip(),
                "category": str(data.get("category", "")).strip(),
                "city": city,
                "state": normalize_english_ascii_text(_first_nonempty(address, ["state", "region", "state_district", "county"])),
                "country": country,
                "country_code": str(address.get("country_code", "")).upper(),
                "address": {k: normalize_english_ascii_text(v) if isinstance(v, str) else v for k, v in address.items()},
                "nearby_places": _nearby_places(address),
                "nearest_well_known_location": nearest,
            }
        )
        return result

    _reverse_geocode_cache[key] = _lookup_json(
        "Nominatim",
        f"{NOMINATIM_REVERSE_URL}?{params}",
        {"User-Agent": NOMINATIM_USER_AGENT, "Accept": "application/json", "Accept-Language": "en"},
        parse,
        log_func,
    )
    return result


def _fetch_wikipedia_nearby_candidates(gps_lat: float, gps_lon: float, log_func=None) -> list[dict]:
    """All articles around the position, which is rounded to 3 decimals (about 100 m)."""
    key = (round(float(gps_lat), 3), round(float(gps_lon), 3))
    if key in _wikipedia_geosearch_cache:
        return _wikipedia_geosearch_cache[key]
    if not WIKIPEDIA_GEOSEARCH_URL:
        _wikipedia_geosearch_cache[key] = []
        return []
    radius = max(10, min(_env_int("PHOTO_METADATA_WIKIPEDIA_RADIUS_METERS", 10000), 10000))
    position = f"{key[0]:.3f}|{key[1]:.3f}"
    params = urllib.parse.urlencode(
        {
            "action": "query",
            "generator": "geosearch",
            "ggscoord": position,
            "ggsradius": str(radius),
            "ggslimit": str(WIKIPEDIA_ARTICLE_LIMIT),
            "prop": "coordinates|description|info",
            "coprop": "type",
            "colimit": "max",
            "codistancefrompoint": position,
            "format": "json",
            "formatversion": "2",
            "uselang": "en",
        }
    )

    def parse(data: Any) -> list[dict]:
        if not isinstance(data, dict) or "error" in data:
            raise ValueError("unusable Wikipedia reply")
        # An area without articles is answered without a "query" key.
        if "query" not in data and data.get("batchcomplete") is True:
            return []
        query = data.get("query")
        pages = query.get("pages") if isinstance(query, dict) else None
        if not isinstance(pages, list):
            raise ValueError("unusable Wikipedia reply")
        if "continue" in data:
            logging.getLogger(__name__).info("Wikipedia answered in parts; the first part is used")
        return [article for article in map(_parse_article, pages) if article["name"]]

    articles = _lookup_json(
        "Wikipedia",
        f"{WIKIPEDIA_GEOSEARCH_URL}?{params}",
        {"User-Agent": NOMINATIM_USER_AGENT, "Accept": "application/json"},
        parse,
        log_func,
        timeout=WIKIPEDIA_TIMEOUT_SECONDS,
        wait_when_throttled=True,
    )
    _wikipedia_geosearch_cache[key] = articles
    return articles


def _wikipedia_text(value: Any) -> str:
    """One bounded line of plain text from Wikipedia; "|" separates the fields."""
    return normalize_english_ascii_text(value).replace("|", "/")[:WIKIPEDIA_TEXT_LIMIT].strip()


def _parse_article(item: Any) -> dict:
    coordinates = item.get("coordinates") or []
    if not isinstance(coordinates, list):
        raise ValueError("unusable Wikipedia reply")
    primary = coordinates[0] if coordinates else {}
    distance = primary.get("dist")
    return {
        "name": _wikipedia_text(item.get("title", "")),
        "description": _wikipedia_text(item.get("description", "")),
        "type": str(primary.get("type") or "").strip().lower(),
        "length": int(item.get("length") or 0),
        "distance_km": float(distance) / 1000 if distance is not None else None,
    }


def _can_be_seen(article: dict) -> bool:
    """Whether the article is about something a photo can show.

    An article without a type and a description can't be judged and counts as not.
    """
    if article["type"] in HIDDEN_TYPES:
        return False
    subject = DESCRIPTION_BREAKS.split(article["description"].lower(), maxsplit=1)[0]
    words = set()
    for word in re.findall(r"[a-z]+", subject):
        words.update((word, word.removesuffix("s"), word.removesuffix("es")))
        if word.endswith("ies"):
            words.add(f"{word[:-3]}y")
    if words & HIDDEN_WORDS:
        return False
    if article["type"] in NATURAL_TYPES or words & VISIBLE_WORDS:
        return True
    return any(re.search(rf"\b{phrase}\b", subject) for phrase in VISIBLE_PHRASES)


def _place_line(article: dict) -> str:
    distance = article["distance_km"]
    fields = [article["name"], "? km" if distance is None else f"{distance:.2f} km"]
    if article["description"]:
        fields.append(article["description"])
    return " | ".join(fields)


def _choose_places(articles: list[dict]) -> tuple[list[dict], list[dict]]:
    """The nearest places, and the best-known visible places among the others."""
    limit = max(1, min(_env_int("PHOTO_METADATA_WIKIPEDIA_LIMIT", 10), 50))
    known_limit = max(0, min(int_setting("geocoding.wikipedia_known_limit", 30), 50))
    unique: dict[str, dict] = {}
    for article in sorted(articles, key=lambda a: (a["distance_km"] is None, a["distance_km"] or 0.0)):
        unique.setdefault(article["name"].lower(), article)
    places = list(unique.values())
    # Longest article first; the stable sort leaves equal lengths nearest first.
    known = sorted(filter(_can_be_seen, places[limit:]), key=lambda a: -a["length"])
    return places[:limit], known[:known_limit]


def _landmark_lists(articles: list[dict]) -> dict[str, list[str]]:
    """The two lists as they are sent to the model."""
    nearest, known = _choose_places(articles)
    return {
        "nearest": [_place_line(article) for article in nearest],
        "best_known": [_place_line(article) for article in known],
    }


def _first_nonempty(mapping: dict, keys: list[str]) -> str:
    for key in keys:
        value = str(mapping.get(key, "")).strip()
        if value:
            return value
    return ""


def _nearby_places(address: dict) -> list[dict]:
    places = []
    seen = set()
    for key in ("attraction", "tourism", "amenity", "building", "historic", "road", "neighbourhood", "suburb", "city_district", "city", "town", "village", "county", "state"):
        value = str(address.get(key, "")).strip()
        if value and value.lower() not in seen:
            seen.add(value.lower())
            places.append({"name": normalize_english_ascii_text(value), "type": key, "source": f"nominatim_address.{key}"})
    return places[:8]


def _clean_model_text(raw):
    if raw is None:
        return ""
    if isinstance(raw, list):
        raw = "\n".join([str(item.get("text", item)) if isinstance(item, dict) else str(item) for item in raw])
    raw = str(raw).strip()
    raw = re.sub(r"^```json\s*|^```\s*|\s*```$", "", raw, flags=re.IGNORECASE)
    return raw.strip()


def _extract_cloud_json_from_text(raw):
    text = _clean_model_text(raw)
    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object found")
    content = text[start:].strip()
    end = content.rfind("}")
    if end != -1:
        content = content[: end + 1]
    return json.loads(content), content


ASCII_TEXT_REPLACEMENTS = {
    "â€™": "'",
    "â€˜": "'",
    "â€œ": '"',
    "â€": '"',
    "â€“": "-",
    "â€”": "-",
}


def normalize_selected_agency(value) -> str:
    value = str(value or "").strip().lower()
    return value if value in VALID_SELECTED_AGENCIES else DEFAULT_SELECTED_AGENCY


def normalize_english_ascii_text(value) -> str:
    text = str(value or "").strip()
    for source, replacement in ASCII_TEXT_REPLACEMENTS.items():
        text = text.replace(source, replacement)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = text.replace("?", "")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


@dataclass
class MetadataResult:
    title: str
    description: str
    keywords: str
    editorial: bool
    city: str
    country: str
    selected_agency: str

    @classmethod
    def from_model_data(cls, data: dict) -> "MetadataResult":
        required = ["title", "description", "keywords", "editorial", "city", "country"]
        missing = [key for key in required if key not in data]
        if missing:
            raise ValueError(f"Missing required keys: {missing}")
        if not isinstance(data["editorial"], bool):
            raise ValueError("'editorial' must be true/false")
        return cls(
            title=normalize_english_ascii_text(data["title"]),
            description=normalize_english_ascii_text(data["description"]),
            keywords=cls._normalize_keywords(data["keywords"]),
            editorial=data["editorial"],
            city=normalize_english_ascii_text(data["city"]),
            country=normalize_english_ascii_text(data["country"]),
            selected_agency=normalize_selected_agency(data.get("selected_agency")),
        )

    @staticmethod
    def _normalize_keywords(keywords) -> str:
        if isinstance(keywords, list):
            cleaned = [normalize_english_ascii_text(item).lower() for item in keywords if isinstance(item, str) and item.strip()]
        elif isinstance(keywords, str):
            cleaned = [normalize_english_ascii_text(part).lower() for part in keywords.split(",") if part.strip()]
        else:
            raise ValueError("'keywords' must be a string or list")
        seen = set()
        deduped = []
        for keyword in cleaned:
            if keyword and keyword not in seen:
                seen.add(keyword)
                deduped.append(keyword)
        return ", ".join(deduped)

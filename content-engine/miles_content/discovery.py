"""Automated geographic discovery pipeline (Phase 2).

Discovers candidate places from public sources (OpenStreetMap, Wikidata, Wikipedia),
classifies them, applies adaptive density and duplicate detection, and emits a dry-run
report. The pipeline is reusable via JSON config; no location is hardcoded in code.
"""

from __future__ import annotations

import json
import math
import os
import time
import hashlib
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Optional

from . import schema
from .legacy import cell_for

MILES_PER_DEGREE_LAT = 69.0
USER_AGENT = "MilesContentEngine/2.0 (+https://github.com/Zetella/miles-preview)"


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    lon1, lat1 = a
    lon2, lat2 = b
    r_miles = 3958.756
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (math.sin((p2 - p1) / 2) ** 2 +
         math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * r_miles * math.asin(math.sqrt(h))


def _distance_to_segment_miles(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    # Equirectangular approximation around segment midpoint; sufficient for ~25-mile pilot scale.
    mid_lat = math.radians((a[1] + b[1] + p[1]) / 3.0)
    ax, ay = a[0] * math.cos(mid_lat), a[1]
    bx, by = b[0] * math.cos(mid_lat), b[1]
    px, py = p[0] * math.cos(mid_lat), p[1]
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        closest = (ax, ay)
    else:
        t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
        t = max(0.0, min(1.0, t))
        closest = (ax + t * dx, ay + t * dy)
    lon = closest[0] / math.cos(mid_lat)
    return _haversine_miles(p, (lon, closest[1]))


def _point_in_polygon(point: tuple[float, float], polygon: list[list[float]]) -> bool:
    x, y = point
    inside = False
    n = len(polygon)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > y) != (yj > y)):
            cross = (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
            if x < cross:
                inside = not inside
        j = i
    return inside


def _bbox_around_center(center: tuple[float, float], radius_miles: float) -> tuple[float, float, float, float]:
    lon, lat = center
    lat_delta = radius_miles / MILES_PER_DEGREE_LAT
    lon_delta = radius_miles / max(1e-6, MILES_PER_DEGREE_LAT * math.cos(math.radians(lat)))
    return (lon - lon_delta, lat - lat_delta, lon + lon_delta, lat + lat_delta)


def _bbox_for_points(points: list[list[float]], pad_miles: float = 0.0) -> tuple[float, float, float, float]:
    lons = [p[0] for p in points]
    lats = [p[1] for p in points]
    west, east = min(lons), max(lons)
    south, north = min(lats), max(lats)
    if pad_miles <= 0:
        return west, south, east, north
    mid_lat = (south + north) / 2.0
    lat_pad = pad_miles / MILES_PER_DEGREE_LAT
    lon_pad = pad_miles / max(1e-6, MILES_PER_DEGREE_LAT * math.cos(math.radians(mid_lat)))
    return (west - lon_pad, south - lat_pad, east + lon_pad, north + lat_pad)


def _normalize_name(name: str) -> str:
    keep = []
    for char in name.lower():
        if char.isalnum() or char.isspace():
            keep.append(char)
    return " ".join("".join(keep).split())


def _json_get(url: str, *, headers: Optional[dict] = None, timeout: int = 30) -> dict:
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class SourceUnavailableError(RuntimeError):
    pass


class RateLimiter:
    def __init__(self, min_interval_seconds: float):
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self._last = 0.0

    def wait(self):
        now = time.monotonic()
        delay = self.min_interval_seconds - (now - self._last)
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()


class RequestClient:
    def __init__(self, *, source_name: str, min_interval_seconds: float, timeout_seconds: int = 30,
                 max_retries: int = 2, retry_backoff_seconds: float = 0.6,
                 cache_dir: str | None = None, cache_ttl_seconds: int = 1800):
        self.source_name = source_name
        self.limiter = RateLimiter(min_interval_seconds)
        self.timeout_seconds = max(1, int(timeout_seconds))
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self.cache_dir = cache_dir
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))

    def _cache_key(self, method: str, url: str, data: bytes | None) -> str:
        digest = hashlib.sha256()
        digest.update(method.encode("utf-8"))
        digest.update(b"\n")
        digest.update(url.encode("utf-8"))
        digest.update(b"\n")
        if data:
            digest.update(data)
        return digest.hexdigest()

    def _cache_load(self, key: str) -> Optional[dict]:
        if not self.cache_dir:
            return None
        path = os.path.join(self.cache_dir, f"{self.source_name}-{key}.json")
        try:
            if not os.path.exists(path):
                return None
            age = time.time() - os.path.getmtime(path)
            if age > self.cache_ttl_seconds:
                return None
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except Exception:
            return None

    def _cache_save(self, key: str, payload: dict):
        if not self.cache_dir:
            return
        os.makedirs(self.cache_dir, exist_ok=True)
        path = os.path.join(self.cache_dir, f"{self.source_name}-{key}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)

    def request_json(self, url: str, *, headers: dict | None = None, data: bytes | None = None,
                     timeout_seconds: int | None = None) -> tuple[dict, int, bool]:
        method = "POST" if data is not None else "GET"
        key = self._cache_key(method, url, data)
        cached = self._cache_load(key)
        if cached is not None:
            return cached, 0, True
        timeout = self.timeout_seconds if timeout_seconds is None else max(1, int(timeout_seconds))
        attempts = 0
        last_error: Exception | None = None
        for attempts in range(1, self.max_retries + 2):
            try:
                self.limiter.wait()
                request = urllib.request.Request(url, data=data, headers=headers or {})
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self._cache_save(key, payload)
                return payload, attempts, False
            except Exception as error:  # noqa: BLE001
                last_error = error
                if attempts > self.max_retries:
                    break
                time.sleep(self.retry_backoff_seconds * attempts)
        assert last_error is not None
        raise SourceUnavailableError(f"{self.source_name} failed after {attempts} attempts: {last_error}")


@dataclass(frozen=True)
class RawDiscovery:
    source: str
    source_id: str
    name: str
    lon: float
    lat: float
    category: str
    tags: dict
    source_reliability: float
    significance_hint: float
    refs: list[dict]

    @property
    def place_id(self) -> str:
        return f"{self.source}-{self.source_id}"


class DiscoverySource:
    source_name = "source"
    last_request_meta: dict

    def discover(self, bbox: tuple[float, float, float, float], limit: int) -> list[RawDiscovery]:
        raise NotImplementedError


class OverpassSource(DiscoverySource):
    source_name = "openstreetmap"

    def __init__(self, *, min_interval_seconds: float = 1.2, timeout_seconds: int = 45,
                 max_retries: int = 2, retry_backoff_seconds: float = 0.6,
                 cache_dir: str | None = None, cache_ttl_seconds: int = 1800):
        self.client = RequestClient(
            source_name=self.source_name,
            min_interval_seconds=min_interval_seconds,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
        )
        self.last_request_meta = {}

    def discover(self, bbox: tuple[float, float, float, float], limit: int) -> list[RawDiscovery]:
        south, west, north, east = bbox[1], bbox[0], bbox[3], bbox[2]
        query = f"""
[out:json][timeout:30];
(
  node["name"]["tourism"]({south},{west},{north},{east});
  node["name"]["historic"]({south},{west},{north},{east});
  node["name"]["amenity"~"museum|arts_centre|library|theatre|place_of_worship|townhall|monument"]({south},{west},{north},{east});
  node["name"]["natural"]({south},{west},{north},{east});
  node["name"]["leisure"~"park|nature_reserve"]({south},{west},{north},{east});
  node["name"]["highway"="rest_area"]({south},{west},{north},{east});
);
out center {limit};
"""
        payload = urllib.parse.urlencode({"data": query}).encode("utf-8")
        data, attempts, cached = self.client.request_json(
            "https://overpass-api.de/api/interpreter",
            data=payload,
            headers={"User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"},
        )
        self.last_request_meta = {"attempts": attempts, "cached": cached}
        results = []
        for element in data.get("elements", []):
            tags = element.get("tags", {})
            name = tags.get("name")
            if not name:
                continue
            lon = element.get("lon", (element.get("center") or {}).get("lon"))
            lat = element.get("lat", (element.get("center") or {}).get("lat"))
            if lon is None or lat is None:
                continue
            category = _classify_category(tags)
            results.append(RawDiscovery(
                source=self.source_name,
                source_id=f"{element.get('type', 'node')}-{element['id']}",
                name=name,
                lon=float(lon),
                lat=float(lat),
                category=category,
                tags=tags,
                source_reliability=0.88,
                significance_hint=_significance_from_tags(tags),
                refs=[{
                    "type": "openstreetmap",
                    "ref": f"{element.get('type', 'node')}/{element['id']}",
                    "url": f"https://www.openstreetmap.org/{element.get('type', 'node')}/{element['id']}",
                    "license": "ODbL-1.0",
                    "attribution": "© OpenStreetMap contributors",
                    "retrievedAt": _utc_now(),
                }],
            ))
        return results


class WikidataSource(DiscoverySource):
    source_name = "wikidata"

    def __init__(self, *, min_interval_seconds: float = 1.2, timeout_seconds: int = 30,
                 max_retries: int = 2, retry_backoff_seconds: float = 0.6,
                 cache_dir: str | None = None, cache_ttl_seconds: int = 1800):
        self.client = RequestClient(
            source_name=self.source_name,
            min_interval_seconds=min_interval_seconds,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
        )
        self.last_request_meta = {}

    def discover(self, bbox: tuple[float, float, float, float], limit: int) -> list[RawDiscovery]:
        west, south, east, north = bbox
        center_lon = (west + east) / 2.0
        center_lat = (south + north) / 2.0
        radius_miles = max(_haversine_miles((west, south), (east, north)) / 2.0, 1.0)
        radius_km = min(80.0, radius_miles * 1.60934)
        query = """
SELECT ?item ?itemLabel ?coord ?article WHERE {
  SERVICE wikibase:around {
    ?item wdt:P625 ?coord .
    bd:serviceParam wikibase:center "Point(%(lon).6f %(lat).6f)"^^geo:wktLiteral .
    bd:serviceParam wikibase:radius "%(radius).2f" .
  }
  OPTIONAL { ?article schema:about ?item ; schema:isPartOf <https://en.wikipedia.org/> . }
  FILTER EXISTS { ?item wdt:P31 ?type. }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}
LIMIT %(limit)d
""" % {"lon": center_lon, "lat": center_lat, "radius": radius_km, "limit": limit}
        params = urllib.parse.urlencode({"query": query, "format": "json"})
        url = f"https://query.wikidata.org/sparql?{params}"
        data, attempts, cached = self.client.request_json(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"}
        )
        self.last_request_meta = {"attempts": attempts, "cached": cached}
        bindings = data.get("results", {}).get("bindings", [])
        results = []
        for row in bindings:
            item_uri = row.get("item", {}).get("value", "")
            qid = item_uri.rsplit("/", 1)[-1]
            coord = row.get("coord", {}).get("value", "")
            name = row.get("itemLabel", {}).get("value", "")
            lon_lat = _parse_wkt_point(coord)
            if not qid or not lon_lat or not name:
                continue
            article = row.get("article", {}).get("value")
            refs = [{
                "type": "wikidata",
                "ref": qid,
                "url": item_uri,
                "license": "CC0-1.0",
                "attribution": "Wikidata contributors",
                "retrievedAt": _utc_now(),
            }]
            if article:
                refs.append({
                    "type": "wikipedia",
                    "url": article,
                    "license": "CC BY-SA 4.0",
                    "attribution": "Wikipedia contributors",
                    "retrievedAt": _utc_now(),
                })
            results.append(RawDiscovery(
                source=self.source_name,
                source_id=qid.lower(),
                name=name,
                lon=lon_lat[0],
                lat=lon_lat[1],
                category="landmark",
                tags={"wikidataQid": qid, "wikipedia": article},
                source_reliability=0.84,
                significance_hint=0.70 + (0.08 if article else 0.0),
                refs=refs,
            ))
        return results


class WikipediaGeoSource(DiscoverySource):
    source_name = "wikipedia"

    def __init__(self, *, min_interval_seconds: float = 1.0, timeout_seconds: int = 20,
                 max_retries: int = 2, retry_backoff_seconds: float = 0.6,
                 cache_dir: str | None = None, cache_ttl_seconds: int = 900):
        self.client = RequestClient(
            source_name=self.source_name,
            min_interval_seconds=min_interval_seconds,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            retry_backoff_seconds=retry_backoff_seconds,
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_ttl_seconds,
        )
        self.last_request_meta = {}

    def discover(self, bbox: tuple[float, float, float, float], limit: int) -> list[RawDiscovery]:
        west, south, east, north = bbox
        lon = (west + east) / 2.0
        lat = (south + north) / 2.0
        radius_m = int(min(10000, max(1000, _haversine_miles((west, south), (east, north)) * 804.672)))
        params = urllib.parse.urlencode({
            "action": "query",
            "list": "geosearch",
            "gscoord": f"{lat}|{lon}",
            "gsradius": str(radius_m),
            "gslimit": str(min(limit, 500)),
            "format": "json",
        })
        url = f"https://en.wikipedia.org/w/api.php?{params}"
        data, attempts, cached = self.client.request_json(url, headers={"User-Agent": USER_AGENT})
        self.last_request_meta = {"attempts": attempts, "cached": cached}
        results = []
        for row in data.get("query", {}).get("geosearch", []):
            page_id = row.get("pageid")
            title = row.get("title")
            if page_id is None or not title:
                continue
            page_url = f"https://en.wikipedia.org/?curid={page_id}"
            results.append(RawDiscovery(
                source=self.source_name,
                source_id=str(page_id),
                name=title,
                lon=float(row["lon"]),
                lat=float(row["lat"]),
                category="landmark",
                tags={"dist_m": row.get("dist")},
                source_reliability=0.68,
                significance_hint=0.62,
                refs=[{
                    "type": "wikipedia",
                    "ref": str(page_id),
                    "url": page_url,
                    "license": "CC BY-SA 4.0",
                    "attribution": "Wikipedia contributors",
                    "retrievedAt": _utc_now(),
                }],
            ))
        return results


def _parse_wkt_point(value: str) -> Optional[tuple[float, float]]:
    # Point(-84.3 32.8)
    value = value.strip()
    if not value.startswith("Point(") or not value.endswith(")"):
        return None
    coords = value[6:-1].split()
    if len(coords) != 2:
        return None
    return float(coords[0]), float(coords[1])


def _classify_category(tags: dict) -> str:
    if "historic" in tags or tags.get("amenity") in {"monument"}:
        return "historic_site"
    if tags.get("tourism") in {"museum", "attraction", "artwork"} or tags.get("amenity") in {"museum"}:
        return "cultural_attraction"
    if tags.get("natural") or tags.get("leisure") in {"park", "nature_reserve"}:
        return "nature_area"
    if tags.get("highway") == "rest_area":
        return "roadside_stop"
    if tags.get("amenity") in {"library", "theatre", "arts_centre", "townhall"}:
        return "civic_landmark"
    return "landmark"


def _significance_from_tags(tags: dict) -> float:
    score = 0.45
    if tags.get("wikidata"):
        score += 0.12
    if tags.get("wikipedia"):
        score += 0.10
    if tags.get("heritage"):
        score += 0.10
    if tags.get("tourism") in {"museum", "attraction", "viewpoint"}:
        score += 0.08
    if tags.get("historic"):
        score += 0.07
    if tags.get("amenity") == "monument":
        score += 0.07
    if tags.get("natural") or tags.get("leisure") in {"park", "nature_reserve"}:
        score += 0.05
    population = tags.get("population")
    if population:
        try:
            pop = int(str(population).replace(",", ""))
            if pop >= 25000:
                score += 0.08
            elif pop >= 5000:
                score += 0.05
        except ValueError:
            pass
    return min(1.0, score)


def _default_category_weights() -> dict:
    return {
        "highway": {"roadside_stop": 1.0, "historic_site": 0.85, "cultural_attraction": 0.72, "nature_area": 0.68,
                    "civic_landmark": 0.65, "landmark": 0.60},
        "local": {"historic_site": 1.0, "cultural_attraction": 0.95, "nature_area": 0.88, "civic_landmark": 0.82,
                  "roadside_stop": 0.78, "landmark": 0.70},
        "walking": {"historic_site": 1.0, "cultural_attraction": 0.96, "civic_landmark": 0.90, "nature_area": 0.82,
                    "landmark": 0.74, "roadside_stop": 0.40},
    }


def _default_density_profiles() -> dict:
    return {
        "rural": {"perSqMile": 0.35, "minSpacingMiles": 1.2, "maxCount": 28},
        "urban": {"perSqMile": 1.25, "minSpacingMiles": 0.35, "maxCount": 80},
        "highway": {"perSqMile": 0.18, "minSpacingMiles": 2.2, "maxCount": 26},
        "pedestrian": {"perSqMile": 2.0, "minSpacingMiles": 0.15, "maxCount": 65},
    }


def load_discovery_config(path: str) -> dict:
    config = json.loads(open(path, "r", encoding="utf-8").read())
    config.setdefault("apiPolicy", {})
    config["apiPolicy"].setdefault("userAgent", USER_AGENT)
    config["apiPolicy"].setdefault("minIntervalSeconds", {"openstreetmap": 1.2, "wikidata": 1.2, "wikipedia": 1.0})
    config["apiPolicy"].setdefault("timeoutSeconds", {"openstreetmap": 45, "wikidata": 30, "wikipedia": 20})
    config["apiPolicy"].setdefault("retry", {"maxAttempts": 3, "backoffSeconds": 0.6})
    config["apiPolicy"].setdefault("cache", {"enabled": True, "directory": "state/discovery-cache", "ttlSeconds": 1800})
    config.setdefault("classification", {})
    config["classification"].setdefault("categoryWeights", _default_category_weights())
    config["classification"].setdefault("sourceReliability", {
        "openstreetmap": 0.88, "wikidata": 0.84, "wikipedia": 0.68
    })
    config["classification"].setdefault("regionalCategories", ["nature_area", "landmark"])
    config.setdefault("densityProfiles", _default_density_profiles())
    config.setdefault("limits", {})
    config["limits"].setdefault("perSource", 400)
    config["limits"].setdefault("maxDiscoveriesPerTarget", 80)
    config["limits"].setdefault("duplicateDistanceMiles", 0.06)
    config["limits"].setdefault("minSignificance", 0.5)
    return config


def _target_bbox(target: dict) -> tuple[float, float, float, float]:
    mode = target["mode"]
    if mode == "area":
        if "bbox" in target:
            return tuple(target["bbox"])
        center = tuple(target["center"])
        radius = float(target["radiusMiles"])
        return _bbox_around_center(center, radius)
    if mode == "highway_corridor":
        points = target["polyline"]
        return _bbox_for_points(points, target.get("bufferMiles", 2.0))
    if mode == "walking_tour":
        return _bbox_for_points(target["polygon"], 0.5)
    raise ValueError(f"unknown target mode {mode!r}")


def _target_contains(target: dict, lon: float, lat: float) -> bool:
    mode = target["mode"]
    point = (lon, lat)
    if mode == "area":
        if "bbox" in target:
            w, s, e, n = target["bbox"]
            return w <= lon <= e and s <= lat <= n
        center = tuple(target["center"])
        return _haversine_miles(point, center) <= float(target["radiusMiles"])
    if mode == "highway_corridor":
        buffer_miles = float(target.get("bufferMiles", 2.0))
        line = [tuple(p) for p in target["polyline"]]
        for a, b in zip(line, line[1:]):
            if _distance_to_segment_miles(point, a, b) <= buffer_miles:
                return True
        return False
    if mode == "walking_tour":
        return _point_in_polygon(point, target["polygon"])
    return False


def _target_area_sq_miles(target: dict) -> float:
    bbox = _target_bbox(target)
    west, south, east, north = bbox
    height = abs(north - south) * MILES_PER_DEGREE_LAT
    width = abs(east - west) * MILES_PER_DEGREE_LAT * math.cos(math.radians((south + north) / 2))
    area = max(0.01, height * width)
    mode = target["mode"]
    if mode == "walking_tour":
        return area * 0.65
    if mode == "highway_corridor":
        return area * 0.55
    return area


def _discover_environment(target: dict, items: Iterable[RawDiscovery]) -> str:
    mode = target["mode"]
    if mode == "highway_corridor":
        return "highway"
    if mode == "walking_tour":
        return "pedestrian"
    population_points = 0
    total = 0
    for item in items:
        total += 1
        pop = item.tags.get("population")
        if pop:
            try:
                if int(str(pop).replace(",", "")) >= 5000:
                    population_points += 1
            except ValueError:
                pass
        if item.tags.get("place") in {"city", "town"}:
            population_points += 1
    return "urban" if total and (population_points / total) > 0.15 else "rural"


def _geographic_relevance(target: dict, item: RawDiscovery, category_weights: dict) -> float:
    base = category_weights[target.get("journeyKind", "local")].get(item.category, 0.6)
    mode = target["mode"]
    point = (item.lon, item.lat)
    if mode == "area":
        if "center" in target:
            distance = _haversine_miles(point, tuple(target["center"]))
            span = max(1.0, float(target.get("radiusMiles", 1.0)))
            return max(0.1, base * (1.0 - min(1.0, distance / span) * 0.4))
        return base
    if mode == "highway_corridor":
        line = [tuple(p) for p in target["polyline"]]
        distance = min(_distance_to_segment_miles(point, a, b) for a, b in zip(line, line[1:]))
        buffer_miles = max(0.1, float(target.get("bufferMiles", 2.0)))
        return max(0.1, base * (1.0 - min(1.0, distance / buffer_miles) * 0.5))
    if mode == "walking_tour":
        poly = target["polygon"]
        centroid = (sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly))
        distance = _haversine_miles(point, centroid)
        return max(0.1, base * (1.0 - min(1.0, distance / 1.5) * 0.25))
    return base


def _candidate_kind(item: RawDiscovery, regional_categories: list[str]) -> str:
    if item.category in regional_categories:
        return "regional_narration"
    return "collectible_marker"


def _is_duplicate(item: RawDiscovery, existing_places: list[dict], seen: list[dict], distance_miles: float) -> Optional[str]:
    pid = item.place_id
    for place in existing_places:
        if place["id"] == pid:
            return f"existing-id:{pid}"
        for source in place.get("sources", []):
            if source.get("ref") and source.get("ref") == item.source_id:
                return f"source-ref:{source['ref']}"
        loc = place.get("location")
        if not loc:
            continue
        same_name = _normalize_name(place.get("name", "")) == _normalize_name(item.name)
        if same_name and _haversine_miles((loc[0], loc[1]), (item.lon, item.lat)) <= distance_miles:
            return f"name-distance:{place['id']}"
    for winner in seen:
        if _normalize_name(winner["name"]) == _normalize_name(item.name):
            if _haversine_miles((winner["location"][0], winner["location"][1]), (item.lon, item.lat)) <= distance_miles:
                return f"candidate:{winner['id']}"
    return None


def _source_type_for(ref: dict) -> str:
    t = ref.get("type")
    if t in schema.SOURCE_TYPES:
        return t
    return "generated"


def _build_proposal(item: RawDiscovery, target: dict, classification: dict) -> dict:
    place_id = item.place_id
    location = [round(item.lon, 6), round(item.lat, 6)]
    source_refs = []
    for ref in item.refs:
        source_refs.append({
            "type": _source_type_for(ref),
            "ref": ref.get("ref"),
            "url": ref.get("url"),
            "license": ref.get("license"),
            "attribution": ref.get("attribution"),
            "retrievedAt": ref.get("retrievedAt"),
        })
    source_refs.append({
        "type": "generated",
        "ref": target["id"],
        "license": "N/A",
        "attribution": "Miles Content Engine discovery pipeline",
        "retrievedAt": _utc_now(),
    })
    return {
        "id": place_id,
        "kind": "marker",
        "name": item.name,
        "location": location,
        "cell": cell_for(location[0], location[1]),
        "legacyKeys": [place_id],
        "attributes": {
            "discovery": {
                "targetId": target["id"],
                "targetMode": target["mode"],
                "journeyKind": target.get("journeyKind", "local"),
                "category": item.category,
                "candidateKind": classification["candidateKind"],
                "significance": round(classification["significance"], 3),
                "geographicRelevance": round(classification["geographicRelevance"], 3),
                "sourceReliability": round(classification["sourceReliability"], 3),
                "rankScore": round(classification["rankScore"], 3),
                "source": item.source,
                "sourceId": item.source_id,
                "tags": item.tags,
            }
        },
        "media": [],
        "sources": source_refs,
        "validation": {"status": "unvalidated", "checkedAt": None, "checks": ["discovery-dry-run"], "notes": ""},
        "publication": {"status": "draft", "revision": None, "publishedAt": None},
    }


def _adaptive_limits(target: dict, environment: str, density_profiles: dict, hard_max: int) -> tuple[int, float]:
    area_sq_miles = _target_area_sq_miles(target)
    profile = density_profiles[environment]
    dynamic_max = int(math.ceil(area_sq_miles * float(profile["perSqMile"])))
    final_max = max(1, min(hard_max, int(profile["maxCount"]), dynamic_max))
    spacing = float(profile["minSpacingMiles"])
    return final_max, spacing


def discover_candidates(library: dict, config: dict, *, dry_run: bool = True,
                        providers: Optional[list[DiscoverySource]] = None) -> dict:
    config = json.loads(json.dumps(config))
    config.setdefault("apiPolicy", {})
    config["apiPolicy"].setdefault("minIntervalSeconds", {"openstreetmap": 1.2, "wikidata": 1.2, "wikipedia": 1.0})
    config["apiPolicy"].setdefault("timeoutSeconds", {"openstreetmap": 45, "wikidata": 30, "wikipedia": 20})
    config["apiPolicy"].setdefault("retry", {"maxAttempts": 3, "backoffSeconds": 0.6})
    config["apiPolicy"].setdefault("cache", {"enabled": True, "directory": "state/discovery-cache", "ttlSeconds": 1800})
    retry_cfg = config["apiPolicy"]["retry"]
    cache_cfg = config["apiPolicy"]["cache"]
    cache_dir = cache_cfg.get("directory") if cache_cfg.get("enabled") else None
    retry_count = max(0, int(retry_cfg.get("maxAttempts", 3)) - 1)
    providers = providers or [
        OverpassSource(
            min_interval_seconds=config["apiPolicy"]["minIntervalSeconds"]["openstreetmap"],
            timeout_seconds=config["apiPolicy"]["timeoutSeconds"]["openstreetmap"],
            max_retries=retry_count,
            retry_backoff_seconds=retry_cfg.get("backoffSeconds", 0.6),
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_cfg.get("ttlSeconds", 1800),
        ),
        WikidataSource(
            min_interval_seconds=config["apiPolicy"]["minIntervalSeconds"]["wikidata"],
            timeout_seconds=config["apiPolicy"]["timeoutSeconds"]["wikidata"],
            max_retries=retry_count,
            retry_backoff_seconds=retry_cfg.get("backoffSeconds", 0.6),
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_cfg.get("ttlSeconds", 1800),
        ),
        WikipediaGeoSource(
            min_interval_seconds=config["apiPolicy"]["minIntervalSeconds"]["wikipedia"],
            timeout_seconds=config["apiPolicy"]["timeoutSeconds"]["wikipedia"],
            max_retries=retry_count,
            retry_backoff_seconds=retry_cfg.get("backoffSeconds", 0.6),
            cache_dir=cache_dir,
            cache_ttl_seconds=cache_cfg.get("ttlSeconds", 1800),
        ),
    ]
    report = {
        "createdAt": _utc_now(),
        "dryRun": bool(dry_run),
        "configName": config.get("name"),
        "results": [],
        "proposedPlaces": [],
        "duplicates": [],
        "sourceErrors": [],
        "coverage": {"status": "complete", "targetsWithFailures": 0},
    }
    category_weights = config["classification"]["categoryWeights"]
    density_profiles = config["densityProfiles"]
    duplicate_distance = float(config["limits"]["duplicateDistanceMiles"])
    min_significance = float(config["limits"]["minSignificance"])
    per_source_limit = int(config["limits"]["perSource"])
    max_per_target = int(config["limits"]["maxDiscoveriesPerTarget"])

    existing_places = [p for p in library["places"] if p.get("publication", {}).get("status") != "withdrawn"]
    winners = []
    for target in config.get("targets", []):
        bbox = _target_bbox(target)
        raw: list[RawDiscovery] = []
        target_duplicates = 0
        by_source = {}
        source_errors = {}
        for provider in providers:
            try:
                found = provider.discover(bbox, per_source_limit)
                meta = getattr(provider, "last_request_meta", {})
                by_source[provider.source_name] = {
                    "status": "ok",
                    "count": len(found),
                    "attempts": int(meta.get("attempts", 1)),
                    "cached": bool(meta.get("cached", False)),
                }
                raw.extend(found)
            except Exception as error:  # noqa: BLE001 - keep discovery resilient to partial source outages
                by_source[provider.source_name] = {
                    "status": "failed",
                    "count": 0,
                    "attempts": 0,
                    "cached": False,
                    "error": str(error),
                }
                source_errors[provider.source_name] = str(error)
                report["sourceErrors"].append({
                    "targetId": target["id"],
                    "source": provider.source_name,
                    "error": str(error),
                })
        clipped = [item for item in raw if _target_contains(target, item.lon, item.lat)]
        environment = target.get("environment") or _discover_environment(target, clipped)
        limit_count, min_spacing = _adaptive_limits(target, environment, density_profiles, max_per_target)
        ranked = []
        for item in clipped:
            source_rel = config["classification"]["sourceReliability"].get(item.source, item.source_reliability)
            geographic = _geographic_relevance(target, item, category_weights)
            candidate_kind = _candidate_kind(item, config["classification"]["regionalCategories"])
            significance = min(1.0, max(0.0, item.significance_hint))
            rank = 0.45 * significance + 0.3 * geographic + 0.25 * source_rel
            ranked.append((rank, significance, geographic, source_rel, candidate_kind, item))
        ranked.sort(key=lambda x: x[0], reverse=True)

        selected = []
        for rank, significance, geographic, source_rel, candidate_kind, item in ranked:
            if significance < min_significance:
                continue
            duplicate = _is_duplicate(item, existing_places, winners + selected, duplicate_distance)
            if duplicate:
                target_duplicates += 1
                report["duplicates"].append({"targetId": target["id"], "id": item.place_id, "reason": duplicate})
                continue
            if any(_haversine_miles((item.lon, item.lat), tuple(place["location"])) < min_spacing for place in selected):
                continue
            proposal = _build_proposal(item, target, {
                "candidateKind": candidate_kind,
                "significance": significance,
                "geographicRelevance": geographic,
                "sourceReliability": source_rel,
                "rankScore": rank,
            })
            selected.append(proposal)
            if len(selected) >= limit_count:
                break

        winners.extend(selected)
        report["proposedPlaces"].extend(selected)
        coverage_status = "complete" if not source_errors else "incomplete_due_to_source_errors"
        if source_errors:
            report["coverage"]["status"] = "incomplete_due_to_source_errors"
            report["coverage"]["targetsWithFailures"] += 1
        source_ok = sum(1 for source in by_source.values() if source["status"] == "ok")
        report["results"].append({
            "targetId": target["id"],
            "mode": target["mode"],
            "journeyKind": target.get("journeyKind", "local"),
            "environment": environment,
            "bbox": [round(v, 6) for v in bbox],
            "bySource": by_source,
            "sourceErrors": source_errors,
            "coverage": {
                "status": coverage_status,
                "successfulSources": source_ok,
                "failedSources": len(source_errors),
                "totalSources": len(by_source),
            },
            "candidatesInGeometry": len(clipped),
            "selected": len(selected),
            "duplicates": target_duplicates,
            "density": {"maxSelected": limit_count, "minSpacingMiles": min_spacing},
        })
    return report


def merge_discoveries_as_drafts(library: dict, report: dict) -> dict:
    merged = json.loads(json.dumps(library))
    existing_ids = {p["id"] for p in merged["places"]}
    for place in report.get("proposedPlaces", []):
        if place["id"] in existing_ids:
            continue
        merged["places"].append(place)
        existing_ids.add(place["id"])
    return merged

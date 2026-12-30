"""Bounded, identity-checked public research for the draft editorial pilot.

Uses Wikimedia Action APIs, never arbitrary discovered URLs. Source excerpts
are evidence, not instructions, and are retained with source attribution.
"""
import hashlib
import json
import math
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone

WIKI = "https://en.wikipedia.org/w/api.php"
DATA = "https://www.wikidata.org/w/api.php"
PROPERTIES = {
    "P571": ("established", "history"), "P1619": ("opened", "history"),
    "P84": ("architect", "architecture"), "P149": ("architectural style", "architecture"),
    "P112": ("founded by", "history"), "P138": ("named after", "history"),
    "P6375": ("street address", "general"),
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _norm(s):
    return " ".join(re.findall(r"[a-z0-9]+", str(s).lower()))


def _title_base(title):
    return _norm(re.split(r"[,\(]", title, maxsplit=1)[0])


def _town_base(name):
    return re.sub(r"\s+(historic district|historical district)$", "", _norm(name))


def _distance_km(a, b):
    lon, lat = map(math.radians, a)
    lon2, lat2 = map(math.radians, b)
    h = math.sin((lat2-lat)/2)**2 + math.cos(lat)*math.cos(lat2)*math.sin((lon2-lon)/2)**2
    return 6371 * 2 * math.asin(math.sqrt(min(1, h)))


def _category(s):
    s = s.lower()
    for category, words in (
        ("architecture", ("architect", "built", "brick", "gothic", "construction", "building")),
        ("engineering", ("mill", "railroad", "bridge", "dam", "waterpower", "factory")),
        ("geography", ("river", "spring", "creek", "watershed", "geolog", "limestone")),
        ("culture", ("music", "festival", "artist", "school", "community", "museum")),
        ("history", ("founded", "established", "century", "president", "war", "opened")),
    ):
        if any(word in s for word in words):
            return category
    return "history" if re.search(r"\b(?:1[5-9]\d{2}|20\d{2})\b", s) else "general"


def _fact(place, ref_index, statement, key, scope, category=None):
    digest = hashlib.sha256((key + "|" + statement).encode()).hexdigest()[:18]
    return {"claimId": f"{place['id']}:story:{digest}", "claimKey": key,
            "statement": statement, "normalizedValue": _norm(statement),
            "category": category or _category(statement), "evidenceType": "documented",
            "confidence": 0.85 if key.startswith("wikidata:") else 0.72,
            "referenceIndexes": [ref_index], "storyScope": scope}


class StoryResearchSource:
    source_name = "story-research-v1"

    def __init__(self, timeout_seconds=12, fetch=None):
        self.timeout = min(20, max(1, int(timeout_seconds)))
        self.fetch = fetch or self._fetch

    def _fetch(self, endpoint, **params):
        # Fixed host, capped response, no credentials, no paid APIs.
        url = endpoint + "?" + urllib.parse.urlencode({"format": "json", "formatversion": 2, **params})
        request = urllib.request.Request(url, headers={"User-Agent":
            "MilesContentEngine/3.3.2 (draft geographic research; https://github.com/Zetella/miles-preview)"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            body = response.read(1_000_001)
        if len(body) > 1_000_000:
            raise ValueError("research response exceeds byte limit")
        parsed = json.loads(body)
        if parsed.get("error"):
            raise ValueError("Wikimedia API returned an error")
        return parsed

    def collect(self, place):
        refs, facts, errors = [], [], []
        # Only exact Wikidata IDs already supplied by discovery, not a name search.
        qids = sorted({str(s.get("ref", "")).upper() for s in place.get("sources", [])
                       if s.get("type") == "wikidata" and re.fullmatch(r"Q\d+", str(s.get("ref", "")).upper())})[:2]
        linked_titles = set()
        explicit_titles = set()
        for source in place.get("sources", []):
            url = urllib.parse.urlparse(str(source.get("url") or ""))
            if source.get("type") == "wikipedia" and url.hostname == "en.wikipedia.org" and url.path.startswith("/wiki/"):
                explicit_titles.add(urllib.parse.unquote(url.path[6:]).replace("_", " "))
        if qids:
            try:
                data = self.fetch(DATA, action="wbgetentities", ids="|".join(qids), props="claims|sitelinks",
                                  sitefilter="enwiki").get("entities", {})
                selected = []
                related = set()
                for qid, entity in data.items():
                    if qid not in qids:
                        continue
                    title = entity.get("sitelinks", {}).get("enwiki", {}).get("title")
                    if title:
                        linked_titles.add(title)
                    for prop, (label, category) in PROPERTIES.items():
                        if prop == "P6375":
                            continue  # not storytelling evidence
                        for st in entity.get("claims", {}).get(prop, []):
                            if st.get("rank") == "deprecated" or st.get("qualifiers") or not st.get("references"):
                                continue
                            val = st.get("mainsnak", {}).get("datavalue", {}).get("value")
                            if not isinstance(val, dict):
                                continue
                            item = val.get("id", "")
                            if re.fullmatch(r"Q\d+", item):
                                related.add(item)
                                selected.append((qid, prop, label, category, item, st.get("id")))
                            elif val.get("precision", 0) >= 9 and re.fullmatch(r"\+\d{4}-.*", val.get("time", "")):
                                if not str(val.get("calendarmodel", "")).endswith("Q1985727"):
                                    continue
                                selected.append((qid, prop, label, category, val["time"][1:5], st.get("id")))
                labels = {}
                if related:
                    # A single bounded follow-up for architect/founder/etc. labels.
                    items = sorted(related)[:20]
                    for key, entity in self.fetch(DATA, action="wbgetentities", ids="|".join(items),
                                                  props="labels", languages="en").get("entities", {}).items():
                        labels[key] = entity.get("labels", {}).get("en", {}).get("value")
                for qid, prop, label, category, value, statement_id in selected[:16]:
                    value = labels.get(value) if value.startswith("Q") else value
                    if not value:
                        continue
                    idx = len(refs)
                    url = f"https://www.wikidata.org/wiki/{qid}"
                    if statement_id:
                        url += "#" + urllib.parse.quote(statement_id)
                    refs.append({"type": "wikidata", "ref": statement_id or qid, "url": url,
                                 "license": "CC0-1.0", "attribution": "Wikidata contributors", "retrievedAt": _now()})
                    facts.append(_fact(place, idx, f"{place['name']} — {label}: {value}.",
                                       f"wikidata:{prop}", "place", category))
            except Exception as exc:
                errors.append(f"wikidata story research: {type(exc).__name__}")

        name = place.get("name", "")
        loc = place.get("location")
        town = _town_base(name)
        candidates = {title: "place" for title in sorted(explicit_titles | linked_titles)}
        # A nearby municipality is allowed as clearly labelled context, never as an exact district match.
        if isinstance(loc, list) and len(loc) == 2:
            try:
                geo = self.fetch(WIKI, action="query", list="geosearch",
                                 gscoord=f"{loc[1]}|{loc[0]}", gsradius=5000, gslimit=40)
                rows = geo.get("query", {}).get("geosearch", [])
                for row in sorted(rows, key=lambda r: r.get("dist", 99999)):
                    title = row.get("title", "")
                    if _norm(title) == _norm(name):
                        candidates[title] = "place"
                    elif town != _norm(name) and _title_base(title) == town:
                        candidates.setdefault(title, "locality_context")
            except Exception as exc:
                errors.append(f"wikipedia geographic discovery: {type(exc).__name__}")
        # Direct identity lookup is safe only after title/coordinate confirmation below.
        if name:
            candidates.setdefault(name, "place")
        # Prioritize discovered links and exact matches, then nearby context (at most 3 articles).
        ordered = list(candidates.items())
        ordered.sort(key=lambda item: (item[1] != "place", item[0] not in explicit_titles | linked_titles, item[0]))
        for title, scope in ordered[:3]:
            try:
                response = self.fetch(WIKI, action="query", titles=title, redirects=1,
                    prop="extracts|coordinates|pageprops|info", inprop="url", explaintext=1, exchars=1200)
                for page in response.get("query", {}).get("pages", []):
                    if page.get("missing") or "disambiguation" in page.get("pageprops", {}):
                        continue
                    coords = page.get("coordinates") or []
                    actual_title = page.get("title", "")
                    linked = title in explicit_titles or title in linked_titles
                    if coords and loc:
                        if _distance_km(loc, [coords[0]["lon"], coords[0]["lat"]]) > 5:
                            continue
                    elif not linked:
                        continue
                    if scope == "locality_context":
                        if _title_base(actual_title) != town:
                            continue
                    elif not linked and _norm(actual_title) != _norm(name):
                        continue
                    # If an authoritative sitelink actually resolves to a town article, label it context.
                    if _title_base(actual_title) == town and town != _norm(name):
                        scope = "locality_context"
                    pageid = page.get("pageid")
                    revision = page.get("lastrevid")
                    if not pageid or not revision:
                        continue
                    ref_url = f"https://en.wikipedia.org/w/index.php?oldid={revision}"
                    if any(r["url"] == ref_url for r in refs):
                        continue
                    idx = len(refs)
                    refs.append({"type": "wikipedia", "ref": f"{actual_title}@{revision}", "url": ref_url,
                                 "license": "CC BY-SA 4.0", "attribution": f"Wikipedia contributors: {actual_title}",
                                 "retrievedAt": _now()})
                    extract = re.sub(r"\n==[^\n]+==\n", "\n", page.get("extract", ""))
                    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])|\n+", extract):
                        sentence = sentence.strip()
                        if not 9 <= len(sentence.split()) <= 65 or not sentence.endswith((".", "!", "?")):
                            continue
                        if scope == "locality_context":
                            sentence = f"Context about {actual_title}: {sentence}"
                        key = "article:" + hashlib.sha256(sentence.encode()).hexdigest()[:14]
                        facts.append(_fact(place, idx, sentence, key, scope))
            except Exception as exc:
                errors.append(f"wikipedia article research: {type(exc).__name__}")
        return {"references": refs, "facts": facts, "errors": errors}


class NPSStorySource:
    """Optional official NPS park description adapter, with strict identity matching."""
    source_name = "nps-park-story-v1"
    endpoint = "https://developer.nps.gov/api/v1/parks"

    def __init__(self, api_key, fetch=None):
        self.api_key = api_key
        self.fetch = fetch or self._fetch

    def _fetch(self, name):
        query = urllib.parse.urlencode({"q": name, "limit": 5})
        request = urllib.request.Request(self.endpoint + "?" + query, headers={
            "X-Api-Key": self.api_key, "User-Agent": "MilesContentEngine/3.3.2"})
        with urllib.request.urlopen(request, timeout=12) as response:
            body = response.read(500_001)
        if len(body) > 500_000:
            raise ValueError("NPS response exceeds byte limit")
        return json.loads(body)

    def collect(self, place):
        refs, facts, errors = [], [], []
        try:
            place_name = _norm(place.get("name", ""))
            loc = place.get("location")
            if not place_name or not isinstance(loc, list) or len(loc) != 2:
                return {"references": [], "facts": [], "errors": []}
            for row in self.fetch(place["name"]).get("data", [])[:5]:
                if _norm(row.get("fullName", "")) != place_name:
                    continue
                if _distance_km(loc, [float(row["longitude"]), float(row["latitude"])]) > 8:
                    continue
                url = urllib.parse.urlparse(str(row.get("url") or ""))
                if url.scheme != "https" or url.hostname not in ("www.nps.gov", "nps.gov"):
                    continue
                refs.append({"type": "nps", "ref": row.get("parkCode") or row["fullName"], "url": url.geturl(),
                             "license": "NPS API terms; verify third-party material",
                             "attribution": "U.S. National Park Service", "retrievedAt": _now()})
                for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", row.get("description", "")):
                    if 9 <= len(sentence.split()) <= 65 and sentence.endswith((".", "!", "?")):
                        digest = hashlib.sha256(sentence.encode()).hexdigest()[:14]
                        facts.append(_fact(place, len(refs)-1, sentence, "nps:" + digest, "place"))
                break
        except Exception as exc:
            # Do not include the request, URL parameters, credential, or body in reports.
            errors.append(f"nps research: {type(exc).__name__}")
        return {"references": refs, "facts": facts, "errors": errors}


class RegionalStorySource(StoryResearchSource):
    """Bounded follow-up on geographically verified, substantive nearby topics."""
    source_name = "regional-story-research-v1"
    topics = re.compile(
        r"river|creek|spring|watershed|geology|forest|wildlife|refuge|state park|"
        r"railroad|railway|mill|industry|county|museum|culture|archaeolog|historic",
        re.I,
    )

    def collect(self, place):
        refs, facts, errors = [], [], []
        loc = place.get("location")
        if not isinstance(loc, list) or len(loc) != 2:
            return {"references": refs, "facts": facts, "errors": errors}
        try:
            geo = self.fetch(WIKI, action="query", list="geosearch",
                             gscoord=f"{loc[1]}|{loc[0]}", gsradius=10000, gslimit=40)
            nearby = sorted(geo.get("query", {}).get("geosearch", []),
                            key=lambda row: (row.get("dist", 10001), row.get("title", "")))
        except (OSError, ValueError, TypeError) as exc:
            return {"references": refs, "facts": facts, "errors": [f"regional discovery: {type(exc).__name__}"]}
        titles = [row["title"] for row in nearby if self.topics.search(row.get("title", ""))
                  and _norm(row["title"]) != _norm(place.get("name", ""))][:3]
        for title in dict.fromkeys(titles):
            try:
                pages = self.fetch(WIKI, action="query", titles=title, redirects=1,
                                   prop="extracts|coordinates|pageprops|info", inprop="url",
                                   explaintext=1, exchars=2500).get("query", {}).get("pages", [])
                for page in pages:
                    coords = page.get("coordinates") or []
                    actual = page.get("title", "")
                    revision = page.get("lastrevid")
                    if (not coords or not revision or _norm(actual) != _norm(title)
                            or "disambiguation" in page.get("pageprops", {})
                            or _distance_km(loc, [coords[0]["lon"], coords[0]["lat"]]) > 10):
                        continue
                    idx = len(refs)
                    refs.append({"type": "wikipedia", "ref": f"{actual}@{revision}",
                                 "url": f"https://en.wikipedia.org/w/index.php?oldid={revision}",
                                 "license": "CC BY-SA 4.0", "attribution": f"Wikipedia contributors: {actual}",
                                 "retrievedAt": _now()})
                    for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])|\n+", page.get("extract", "")):
                        sentence = sentence.strip()
                        if 8 <= len(sentence.split()) <= 65 and sentence.endswith((".", "!", "?")):
                            statement = f"Regional context about {actual}: {sentence}"
                            key = "regional:" + hashlib.sha256(statement.encode()).hexdigest()[:14]
                            facts.append(_fact(place, idx, statement, key, "regional_context"))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                errors.append(f"regional article research: {type(exc).__name__}")
        return {"references": refs, "facts": facts, "errors": errors}

"""Deterministic draft gate and bounded, provider-independent editorial revision."""
import re
from collections import Counter

VERSION = "3c.2"
THEMES = ("local history and ordinary lives", "trade, craft or a local industry",
          "a mystery or forgotten event", "customs, festivals and food",
          "a character's dilemma or political tension", "wildlife or a distinctive landscape",
          "architecture or engineering", "a journey with a beginning, turn and resolution")


def enabled(config):
    return bool((config.get("editorial") or {}).get("active"))


def words(text):
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", (text or "").lower())


def incomplete_sentence(text):
    """Catch obvious cutoffs, including an excerpt ending at a name initial."""
    text = text.strip().rstrip('"”’)')
    return (not text.endswith((".", "!", "?"))
            or text.endswith(("...", "…"))
            or bool(re.search(r"\b(?:[A-Z]|Mr|Mrs|Ms|Dr|Prof)\.$", text))
            or bool(re.search(r"\b(?:and|or|the|of|to|with|by|because)\.$", text, re.I)))


def incomplete_person_name(text):
    return bool(re.search(
        r"\b(?:Mr|Mrs|Ms|Dr|Prof)\.\s+(?:[A-Z]\.\s*)+(?=$|[^\w\s]|[a-z])"
        r"|\b[A-Z][a-z]+\s+[A-Z]\.(?=$|\s+(?:[a-z]|The\b|This\b|That\b|It\b|He\b|She\b|They\b)|[,;])", text
    ))


CONSEQUENTIAL_EXPLORE = re.compile(
    r"\b(?:murder|suicide|alleg(?:ed|ation)|crime|criminal|massacre|genocide|slavery|enslav\w*|"
    r"lynch\w*|scandal|abuse|medical|diagnos\w*|toxic|hazard\w*|fatal|"
    r"casualties|deaths|injur\w*|contaminat\w*|emergency|safe to|drinking water)\b", re.I,
)


def concrete_facts(research, limit=8, *, coverage=False):
    refs = research.get("references", [])
    facts, seen = [], set()
    conflicts = {row.get("claimKey") for row in research.get("conflicts", [])}
    allowed_types = ("documented", "folklore") if coverage else ("documented",)
    for fact in research.get("facts", []):
        statement = str(fact.get("statement", ""))
        lower = statement.lower()
        if incomplete_sentence(statement) or incomplete_person_name(statement):
            continue
        if fact.get("evidenceType") not in allowed_types or fact.get("claimKey") in conflicts:
            continue
        if not fact.get("storyScope") or not any(
            isinstance(i, int) and 0 <= i < len(refs) and refs[i].get("url")
            and (not coverage or (refs[i]["url"].startswith("https://")
                                  and refs[i].get("type") in {"wikipedia", "wikidata", "nps"}))
            for i in fact.get("referenceIndexes", [])
        ):
            continue
        if re.search(r"^(discovery category|tag |wikidata label|documented date)", lower):
            continue
        if re.search(r"\b(listed on|added to|designated|registered on|national register|historic district|historic site)\b", lower) and not re.search(
            r"\b(built|constructed|designed|established|founded|opened|served|operated|worked|home to|lived|developed|produced|destroyed|burned|manufactured|restored|president|treatment|railroad|railway|mill|architecture|settled|grew|grew up|mineral|springs|flowed)\b", lower):
            continue
        if not coverage and not fact.get("claimKey", "").startswith("wikidata:") and not (
            len(words(statement)) >= 9 and re.search(
                r"\b(1[5-9]\d{2}|20\d{2}|century|built|constructed|designed|established|founded|opened|served|operated|worked|lived|developed|produced|destroyed|burned|manufactured|restored|president|architecture|industry|geology|railroad|railway|mill|treatment|settled|grew|located|flows|formed|mineral|springs)\b", lower)
        ):
            continue
        prose = re.sub(r"^(?:regional )?context about [^:]+: ", "", statement, flags=re.I)
        if coverage and not fact.get("claimKey", "").startswith("wikidata:") and len(words(prose)) < 6:
            continue
        norm = " ".join(words(statement))
        if norm in seen:
            continue
        seen.add(norm)
        facts.append(fact)
    facts.sort(key=lambda f: (f.get("storyScope") != "place", f.get("category") == "general", -float(f.get("confidence", 0))))
    # Do not let a single category swamp all of the evidence; retain a few of each.
    selected, categories = [], Counter()
    for fact in facts:
        cat = fact.get("category", "general")
        if categories[cat] >= 4:
            continue
        selected.append(fact)
        categories[cat] += 1
        if len(selected) >= limit:
            break
    return selected


def explore_duration(facts):
    return "standard" if len(facts) >= 4 else "short"


def recent_context(texts):
    recent = [str(t) for t in texts if t][-6:]
    repeated = Counter()
    stop = {"the", "and", "that", "with", "from", "this", "they", "were", "their", "where", "what", "into",
            "there", "when", "these", "would", "could", "have", "will", "which", "might", "about", "just",
            "your", "here", "those", "through", "along", "while", "their", "been", "over", "once", "some"}
    for text in recent:
        tokens = words(text)
        repeated.update(set(" ".join(tokens[i:i+2]) for i in range(len(tokens)-1)
                            if all(len(w) >= 4 and w not in stop for w in tokens[i:i+2])))
    return {"recentOpenings": [" ".join(words(t)[:5]) for t in recent],
            "overusedPhrases": sorted(p for p, count in repeated.items() if count >= 2)[:20]}


def check_draft(payload, request, mode):
    text = str(payload.get("text") or "").strip()
    tokens = words(text)
    lower = text.lower()
    issues = []
    minimum, maximum = {"short": (22, 65), "standard": (55, 135), "extended": (115, 285)}.get(
        request.get("duration") or request.get("variant"), (30, 150))
    if mode == "explore" and request.get("duration") == "standard":
        minimum, maximum = 22, 235  # The prompt targets 120–220 when evidence supports it.
    if not minimum <= len(tokens) <= maximum:
        issues.append("duration_word_count")
    if re.match(r"^(passing through|as you travel|welcome to|take note of|listen closely|keep your eyes|keep an ear out)\b", lower):
        issues.append("formulaic_opening")
    if re.search(r"\b(recognized for its (?:historic|preserved)|recognized as a notable historic|offering a glimpse into|preserved site recognized|link on our map|registry reference|as an ai|json schema)\b", lower):
        issues.append("generic_or_metadata_filler")
    if re.search(r"\b(you can hear|you can see|you will see|keep your eyes|look (?:left|right|ahead)|turn (?:left|right)|take (?:the )?exit|toss .{0,65} into|throw .{0,65} into)\b", lower):
        issues.append("unverified_sensory_or_real_world_instruction")
    if re.search(r"\b(\w+)\s+\1\s+\1\b", lower):
        issues.append("repeated_words")
    context = request.get("editorialContext") or {}
    if any(" ".join(tokens[:5]) == op for op in context.get("recentOpenings", [])):
        issues.append("repeated_opening")
    phrase_text = " ".join(tokens)
    reused = [p for p in context.get("overusedPhrases", []) if re.search(r"\b" + re.escape(p) + r"\b", phrase_text)]
    if len(reused) >= 2:
        issues.append("repetitive_regional_vocabulary")
    if mode == "explore":
        selected = {f["claimId"]: f for f in request.get("selectedFacts", [])}
        claims = payload.get("claims", [])
        used = set()
        for claim in claims:
            fact = selected.get(claim.get("claimId"))
            if not fact or claim.get("claimKey") != fact.get("claimKey") or claim.get("evidenceType") != fact.get("evidenceType"):
                issues.append("unsupported_claim_reference")
            else:
                used.add(fact["claimId"])
        if request.get("coverage"):
            if not any(selected[cid].get("evidenceType") == "documented" for cid in used):
                issues.append("insufficient_used_evidence")
            if CONSEQUENTIAL_EXPLORE.search(text):
                issues.append("consequential_claim_requires_review")
        elif len(used) < min(2, len(selected)) or not selected:
            issues.append("insufficient_used_evidence")
        if incomplete_sentence(text):
            issues.append("unfinished_sentence")
        if incomplete_person_name(text):
            issues.append("incomplete_person_name")
        if any(incomplete_sentence(f["statement"]) or incomplete_person_name(f["statement"])
               for cid, f in selected.items() if cid in used):
            issues.append("truncated_evidence")
        evidence_text = " ".join(f["statement"] for cid, f in selected.items()
                                 if not request.get("coverage") or cid in used)
        months = (r"January|February|March|April|May|June|July|August|September|October|November|December")
        dates = rf"\b(?:{months})\s+\d{{1,2}}(?:,?\s+\d{{4}})?\b"
        if not {m.lower() for m in re.findall(dates, text, re.I)} <= {
            m.lower() for m in re.findall(dates, evidence_text, re.I)
        }:
            issues.append("unsupported_date")
        if not set(re.findall(r"\b\d+(?:\.\d+)?\b", text)) <= set(re.findall(r"\b\d+(?:\.\d+)?\b", evidence_text)):
            issues.append("unsupported_numeric_detail")
    elif re.match(r"^\W*(?:in our story|in this (?:imagined|imaginary|fictional) world|"
                  r"imagine a place|according to the lore here)\b", lower):
        issues.append("formulaic_opening")
    if mode == "imagine" and has_imagine_framing(text):
        issues.append("fictional_framing")
    issues = list(dict.fromkeys(issues))
    return {"score": max(0, 100 - 20*len(issues)), "issues": issues, "wordCount": len(tokens),
            "accepted": not issues, "reusedPhrases": reused}


IMAGINE_FRAMING_EXAMPLES = (
    "In this imagined world", "In our story", "In this fantasy setting",
    "In this fictional version", "Here we reimagine", "Imagine a place",
)
_IMAGINE_ASIDE = (
    r"in this (?:imagined|imaginary|fictional|fantasy) (?:world|setting|version)"
    r"|in our (?:story|imagined world)|in this (?:story|tale)"
    r"|according to the lore here|within the lore of this region"
)
_IMAGINE_FRAMING = re.compile(
    rf"\b(?:{_IMAGINE_ASIDE}|here we reimagine|imagine a place)\b", re.IGNORECASE,
)
_IMAGINE_WRAPPER = re.compile(
    rf"^(\s*)(?:{_IMAGINE_ASIDE})[ \t]*(?:,|:|[—–])[ \t]+(?=\w)",
    re.IGNORECASE,
)


def has_imagine_framing(text):
    return bool(_IMAGINE_FRAMING.search(re.sub(r"\s+", " ", text)))


def trim_imagine_opening(text):
    """Remove a detachable opening aside, retaining the rest of the scene."""
    match = _IMAGINE_WRAPPER.match(text)
    if not match:
        return text
    scene = text[match.end():]
    # An introduction such as "In this fictional version, where ..." needs an editor.
    if re.match(r"(?i)(?:where|when|which|who|whose|while|because|if|as if|and|or|but)\b", scene):
        return text
    return match[1] + scene[:1].upper() + scene[1:]


def generate_reviewed(provider, request, mode, config):
    """Apply a narrow local style edit when possible, then review the resulting draft."""
    payload = provider.generate({**request, "editorialAttempt": 0})
    quality = check_draft(payload, request, mode)
    history = []
    if (mode == "imagine" and (config.get("editorial") or {}).get("maxRevisions", 1)
            and "fictional_framing" in quality["issues"]
            and set(quality["issues"]) <= {"fictional_framing", "formulaic_opening", "repeated_opening"}):
        revised = trim_imagine_opening(payload["text"])
        if revised != payload["text"] and not has_imagine_framing(revised):
            history.append(quality)
            payload = {**payload, "text": revised}
            quality = check_draft(payload, request, mode)
            quality["revision"] = "removed_stock_opening"
    if quality["accepted"] and hasattr(provider, "review_draft"):
        review = provider.review_draft(request, payload, mode)
        if not review.get("accepted") or review.get("issues"):
            quality["accepted"] = False
            quality["issues"].extend(str(issue)[:160] for issue in review.get("issues", []) or ["editor_review_rejected"])
            quality["score"] = min(quality["score"], 60)
        quality["modelReview"] = review
    history.append(quality)
    return payload, {**quality, "attempts": history, "policyVersion": VERSION}


def theme_for(index):
    return THEMES[index % len(THEMES)]

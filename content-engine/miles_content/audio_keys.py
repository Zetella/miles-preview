"""Audio cache keys. These reproduce the existing filename hashes in premium/generate*.py
so audio already generated is recognised as satisfying a request (no repeat spend)."""

import hashlib
import json

GEMINI_PROFILE = {
    "id": "gemini-algieba-v1", "provider": "gemini", "model": "gemini-3.8-flash-tts",
    "voice": "Algieba", "language": "en-US", "encoding": "MP3", "sampleRate": 44100,
    "style": ("Friendly, confident local tour guide. Conversational, enthusiastic, "
              "knowledgeable, with clear projection and natural pacing. "
              "No whispering or exaggerated drama."),
}
NEURAL2_PROFILE = {
    "id": "neural2-d-v1", "provider": "neural2", "voice": "en-US-Neural2-D",
    "language": "en-US", "speakingRate": 0.95, "encoding": "MP3",
}
PROFILES = {p["id"]: p for p in (GEMINI_PROFILE, NEURAL2_PROFILE)}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def cache_key(profile, text):
    """20-hex-character key identifying exactly one (voice settings, text) pair."""
    if profile["provider"] in ("gemini", "gemini-cloud"):
        settings = json.dumps([profile["model"], profile["voice"], profile["style"], "MP3",
                               profile["sampleRate"], text], ensure_ascii=False)
    elif profile["provider"] == "neural2":
        # generate.py hashes the id-free identity string; the id is not part of the hash.
        settings = f"{profile['voice']}\n{profile['language']}\n0.95\n{profile['encoding']}\n{text}"
    else:
        raise ValueError("unknown provider " + profile["provider"])
    return _sha(settings.encode("utf-8"))[:20]

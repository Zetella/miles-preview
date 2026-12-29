"""Read-only in-memory content library implementing interfaces.ContentLibrary."""

from .interfaces import AudioPreference, PlaceQuery


class Library:
    def __init__(self, data):
        self.data = data
        self._places = {p["id"]: p for p in data["places"]}
        self._narrations = {}
        for n in data["narrations"]:
            self._narrations.setdefault(n["placeId"], []).append(n)
        self._audio = {}
        for a in data["audio"]:
            self._audio.setdefault(a["narrationId"], []).append(a)

    def manifest(self):
        return {"schemaVersion": self.data["schemaVersion"], "libraryRevision": self.data["libraryRevision"],
                "places": len(self._places)}

    def get_place(self, place_id):
        place = self._places.get(place_id)
        if place is None:  # resolve renamed ids so saved data keeps working
            place = next((p for p in self._places.values() if place_id in p.get("legacyKeys", [])), None)
        return place

    def query_places(self, query: PlaceQuery):
        west, south, east, north = query.bbox
        found = []
        for p in self._places.values():
            loc = p["location"]
            if (p["publication"]["status"] == "published" and loc and
                    west <= loc[0] <= east and south <= loc[1] <= north and
                    any(n["experience"] == query.experience for n in self._narrations.get(p["id"], []))):
                found.append(p)
        return sorted(found, key=lambda p: p["id"])[:query.limit]

    def narrations_for(self, place_id, experience="explore"):
        return [n for n in self._narrations.get(place_id, [])
                if n["experience"] == experience and n["publication"]["status"] == "published"]

    def resolve_audio(self, narration_id, preference: AudioPreference = AudioPreference()):
        for tier in preference.tiers:
            for asset in self._audio.get(narration_id, []):
                if asset["tier"] == tier and asset["status"] == "ready":
                    return asset
        return None  # caller may only fall back to device narration if preference allows

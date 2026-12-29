"""Contracts between the Content Engine, the content library and the Journey Engine.

Ownership rules (see docs/content-engine/ARCHITECTURE.md):
  * Content Engine  - the only writer. Creates drafts, validates, generates, publishes.
  * Content library - read-only to everything else. Serves published records only.
  * Journey Engine  - the existing player in index.html. Reads the library and decides
                      what plays and when; it never writes content and never calls paid APIs.
They communicate only through these data shapes, so each can change independently.
"""

from dataclasses import dataclass, field
from typing import Optional, Protocol, Sequence


@dataclass(frozen=True)
class PlaceQuery:
    """What the Journey Engine asks the library for. Bounding box is [west, south, east, north]."""
    bbox: tuple
    journey_kind: str = "local"        # highway | local | walking
    experience: str = "explore"        # explore | imagine | create
    limit: int = 200


@dataclass(frozen=True)
class AudioPreference:
    tiers: Sequence[str] = ("premium",)           # standard tier is a later phase
    allow_device_fallback: bool = False           # browser/device narration; off by default


@dataclass(frozen=True)
class DemandSignal:
    """Coarse, privacy-preserving signal from the app to the Content Engine.
    Contains 1-degree cells and counts only - never raw GPS tracks or user identifiers."""
    cell: str
    journey_kind: str
    sessions: int = 1
    uncovered_markers: int = 0                    # places played without matching premium audio


@dataclass
class GenerationRequest:
    narration_id: str
    profile_id: str
    priority: int = 0
    reason: str = "predicted"                     # predicted | on_demand | backfill


class ContentLibrary(Protocol):
    """Read-only. Implementations: the in-memory Library, later an HTTPS client of the static layout."""

    def manifest(self) -> dict: ...
    def get_place(self, place_id: str) -> Optional[dict]: ...
    def query_places(self, query: PlaceQuery) -> list: ...
    def narrations_for(self, place_id: str, experience: str = "explore") -> list: ...
    def resolve_audio(self, narration_id: str, preference: AudioPreference) -> Optional[dict]: ...


class JourneyEngine(Protocol):
    """What the Content Engine may observe from the player (nothing else)."""

    def demand_signals(self) -> Sequence[DemandSignal]: ...


class ContentEngine(Protocol):
    """Autonomous producer. Every method that could spend money goes through Budget first."""

    def plan(self, signals: Sequence[DemandSignal]) -> Sequence[GenerationRequest]: ...
    def run_pending(self, max_jobs: int) -> dict: ...
    def publish(self) -> dict: ...


class AudioProvider(Protocol):
    """Paid synthesis adapter. Intentionally has no implementation in Phase 1."""

    def estimate_micro_usd(self, profile: dict, text: str) -> int: ...
    def synthesize(self, profile: dict, text: str) -> bytes: ...


class DisabledProvider:
    """Default provider: estimates work (for dry runs) but can never synthesize."""

    def __init__(self, pricing):
        self.pricing = pricing

    def estimate_micro_usd(self, profile, text):
        from .budget import estimate_micro_usd
        return estimate_micro_usd(self.pricing, profile, text)

    def synthesize(self, profile, text):
        raise PermissionError("Paid synthesis is disabled in Phase 1.")

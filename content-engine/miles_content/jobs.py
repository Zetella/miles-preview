"""Generation job tracking and duplicate prevention.

A job is identified by a dedupe key (for audio: profile + cache key, the same hash the
existing generators put in filenames). Submitting the same key twice never creates a second
paid job, and audio already in the library satisfies a request at zero cost.
"""

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .audio_keys import PROFILES, cache_key
from .budget import BudgetError, estimate_micro_usd

STATUSES = ("queued", "reserved", "running", "succeeded", "failed", "blocked_budget",
            "needs_review", "cancelled", "satisfied")
TRANSITIONS = {
    "queued": {"reserved", "blocked_budget", "cancelled"},
    "blocked_budget": {"queued", "cancelled"},
    "reserved": {"running", "queued", "cancelled"},
    "running": {"succeeded", "failed", "needs_review"},
    "failed": {"queued"},          # retry, bounded by maxAttempts
    "needs_review": {"succeeded", "failed", "cancelled"},  # human resolves ambiguous spend
    "succeeded": set(), "cancelled": set(), "satisfied": set(),
}
ACTIVE = ("queued", "reserved", "running", "blocked_budget", "needs_review")
MAX_ATTEMPTS = 3


def audio_dedupe_key(profile, text):
    return f"audio:{profile['id']}:{cache_key(profile, text)}"


class JobStore:
    def __init__(self, path, clock=lambda: datetime.now(timezone.utc)):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _locked(self):
        with open(str(self.path) + ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(self.path.read_text("utf-8")) if self.path.exists() else {"version": 1, "jobs": {}}
            yield state
            temporary = None
            try:
                with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as handle:
                    temporary = Path(handle.name)
                    json.dump(state, handle, indent=1, sort_keys=True)
                os.replace(temporary, self.path)
            finally:
                if temporary is not None and temporary.exists():
                    temporary.unlink()

    def all(self):
        with self._locked() as state:
            return list(state["jobs"].values())

    def get(self, job_id):
        with self._locked() as state:
            return state["jobs"].get(job_id)

    def submit(self, dedupe_key, kind, payload, estimate_micro, priority=0, satisfied=False):
        """Create a job unless one for the same dedupe key is active or already done."""
        job_id = "job-" + dedupe_key.replace(":", "-")
        with self._locked() as state:
            existing = state["jobs"].get(job_id)
            if existing and existing["status"] != "cancelled":
                return existing, False
            job = {"id": job_id, "dedupeKey": dedupe_key, "kind": kind, "payload": payload,
                   "estimateMicroUsd": estimate_micro, "actualMicroUsd": None, "priority": priority,
                   "status": "satisfied" if satisfied else "queued", "attempts": 0, "error": None,
                   "createdAt": self.clock().isoformat(), "updatedAt": self.clock().isoformat()}
            state["jobs"][job_id] = job
            return job, True

    def transition(self, job_id, status, **fields):
        with self._locked() as state:
            job = state["jobs"][job_id]
            if status not in TRANSITIONS[job["status"]]:
                raise ValueError(f"{job_id}: {job['status']} -> {status} is not allowed")
            if status == "queued" and job["status"] == "failed" and job["attempts"] >= MAX_ATTEMPTS:
                raise ValueError(f"{job_id}: retry limit reached")
            if status == "running":
                job["attempts"] += 1
            job.update(fields, status=status, updatedAt=self.clock().isoformat())
            return dict(job)

    def next_queued(self):
        with self._locked() as state:
            queued = [j for j in state["jobs"].values() if j["status"] == "queued"]
            return min(queued, key=lambda j: (-j["priority"], j["createdAt"], j["id"]), default=None)


def plan_audio(library, jobs, config, profile_id, narration_ids=None, priority=0):
    """Dry-run planner: queue jobs for narrations that lack ready audio. Makes no paid calls.

    Returns {"queued": [...], "satisfied": n, "duplicates": n, "estimateMicroUsd": total}.
    """
    profile = PROFILES[profile_id]
    ready = {(a["profileId"], a["cacheKey"]) for a in library["audio"] if a["status"] == "ready"}
    result = {"queued": [], "satisfied": 0, "duplicates": 0, "estimateMicroUsd": 0}
    for narration in library["narrations"]:
        if narration_ids is not None and narration["id"] not in narration_ids:
            continue
        if narration["publication"]["status"] == "withdrawn":
            continue
        if (narration.get("variant") or {}).get("edition") == "3c.2":
            validation = (narration.get("validation") or {}).get("status")
            if validation != "human_approved" and (validation != "auto_passed" or not
                    (narration.get("editorial") or {}).get("accepted")):
                result["blockedEditorial"] = result.get("blockedEditorial", 0) + 1
                continue
        key = cache_key(profile, narration["text"])
        if (profile_id, key) in ready:
            result["satisfied"] += 1
            continue
        estimate = estimate_micro_usd(config["pricing"], profile, narration["text"])
        job, created = jobs.submit(audio_dedupe_key(profile, narration["text"]), "audio_tts",
                                   {"narrationId": narration["id"], "profileId": profile_id},
                                   estimate, priority)
        if created:
            result["queued"].append(job["id"])
            result["estimateMicroUsd"] += estimate
        else:
            result["duplicates"] += 1
    return result


def claim_next(jobs, budget, config):
    """Reserve funds for the highest-priority queued job. Returns the job or None.

    If the budget refuses, the job is parked as blocked_budget (no cost, no loss) and the
    caller should stop - nothing may run. Paid synthesis itself is not performed here.
    """
    job = jobs.next_queued()
    if job is None:
        return None
    try:
        budget.reserve(job["id"], job["estimateMicroUsd"], background=job["priority"] < 100)
    except BudgetError as error:
        jobs.transition(job["id"], "blocked_budget", error=str(error))
        return None
    return jobs.transition(job["id"], "reserved")


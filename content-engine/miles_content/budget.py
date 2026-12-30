"""Application-enforced spending limits.

Money is integer micro-USD (1e-6 dollars) so totals never drift. Cloud billing budgets only
alert after the fact; this ledger is the gate: spend must be *reserved* before any paid call
and a reservation that would breach a limit is refused. State lives in one JSON file written
atomically under an exclusive file lock, so concurrent workers cannot both pass the check.
"""

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MICRO = 1_000_000


class BudgetError(Exception):
    """Raised when a reservation would breach a limit or spending is paused."""


def usd_to_micro(usd):
    return round(usd * MICRO)


def estimate_micro_usd(pricing, profile, text):
    """Conservative pre-call estimate; mirrors the rates used by the existing generators."""
    chars = len(text)
    if profile["provider"] == "neural2":
        raw = chars * pricing["neural2UsdPerMillionChars"]  # $/M chars == micro-USD per char
    else:
        # Same model as premium/generate_explore_cloud.py: 100 wpm, 25 audio tokens/s.
        seconds = len(text.split()) / pricing["wordsPerMinute"] * 60
        raw = seconds * pricing["audioTokensPerSecond"] * pricing["geminiAudioUsdPerMillionTokens"]
        raw += chars / 4 * pricing["geminiInputUsdPerMillionTokens"]
    return int(raw * pricing["safetyMultiplier"]) + 1


def _now():
    return datetime.now(timezone.utc)


class Budget:
    def __init__(self, path, config, clock=_now, *, run_id=None, run_cap_micro=None):
        self.path, self.config, self.clock = Path(path), config["budget"], clock
        self.run_id, self.run_cap_micro = run_id, run_cap_micro
        if (run_id is None) != (run_cap_micro is None) or (run_cap_micro is not None and run_cap_micro <= 0):
            raise ValueError("A run budget needs an ID and a positive spending cap.")

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(self.path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self._read()
            yield state
            self._write(state)

    def _read(self):
        if not self.path.exists():
            return {"version": 1, "entries": [], "paused": None}
        return json.loads(self.path.read_text("utf-8"))

    def _write(self, state):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(state, handle, indent=1, sort_keys=True)
            os.replace(temporary, self.path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    # -- accounting ---------------------------------------------------------
    def _totals(self, state, prefix):
        """Sum spent and still-reserved micro-USD for timestamps starting with prefix."""
        settled = {e["jobId"] for e in state["entries"] if e["type"] in ("commit", "release")}
        reserved = sum(e["micro"] for e in state["entries"] if e["type"] == "reserve"
                       and e["jobId"] not in settled)
        spent = sum(e["micro"] for e in state["entries"] if e["type"] == "commit" and e["ts"].startswith(prefix))
        return spent, reserved

    def status(self):
        return self._status(self._read())

    def run_totals(self, state=None):
        state = self._read() if state is None else state
        if self.run_id is None:
            return 0, 0
        jobs = {e["jobId"] for e in state["entries"] if e.get("runId") == self.run_id}
        return self._totals({"entries": [e for e in state["entries"] if e["jobId"] in jobs]}, "")

    def require_settled(self, scopes):
        entries = self._read()["entries"]
        jobs = {e["jobId"] for e in entries if e.get("scope") in scopes}
        settled = {e["jobId"] for e in entries if e["type"] in ("commit", "release")}
        if jobs - settled or any(e["jobId"] in jobs and e.get("uncertain") for e in entries):
            raise BudgetError("Corridor billing is unsettled or uncertain; reconcile before resuming.")

    def _status(self, state):
        now = self.clock()
        cap = usd_to_micro(self.config["monthlyCapUsd"])
        spent, reserved = self._totals(state, now.strftime("%Y-%m"))
        day_spent, day_reserved = self._totals(state, now.strftime("%Y-%m-%d"))
        used = spent + reserved
        level = "ok"
        for fraction in sorted(self.config["softAlertFractions"]):
            if used >= cap * fraction:
                level = f"alert-{int(fraction * 100)}"
        if state["paused"] or spent >= cap:
            level = "paused"
        return {"period": now.strftime("%Y-%m"), "capMicroUsd": cap, "spentMicroUsd": spent,
                "reservedMicroUsd": reserved, "remainingMicroUsd": max(0, cap - used),
                "daySpentMicroUsd": day_spent + day_reserved, "level": level, "paused": state["paused"]}

    # -- operations ---------------------------------------------------------
    def reserve(self, job_id, micro, background=True, *, logical_id=None, scope=None, max_requests=None, legacy_job_id=None):
        """Hold funds for a job. Raises BudgetError instead of ever exceeding a limit."""
        if micro < 0:
            raise ValueError("negative amount")
        with self._locked() as state:
            if any(e["type"] == "reserve" and e["jobId"] == job_id for e in state["entries"]):
                raise BudgetError(f"{job_id} already has a reservation")
            if legacy_job_id:
                old = [e for e in state["entries"] if e["jobId"] == legacy_job_id]
                if any(e["type"] == "reserve" for e in old) and not any(e["type"] in ("commit", "release") for e in old):
                    raise BudgetError("Unsettled legacy reservation; reconcile billing before retrying")
            if logical_id:
                related = [e for e in state["entries"] if e.get("logicalId") == logical_id]
                settled = {e["jobId"] for e in related if e["type"] in ("commit", "release")}
                if any(e["type"] == "reserve" and e["jobId"] not in settled for e in related):
                    raise BudgetError("Unsettled prior request; reconcile billing before retrying")
                if any(e.get("uncertain") for e in related):
                    raise BudgetError("Prior request has uncertain billing; reconcile before retrying")
                if any("checkpoint" in e for e in related):
                    raise BudgetError("Request already completed; reload its checkpoint")
            if max_requests is not None and sum(e["type"] == "reserve" and e.get("scope") == scope for e in state["entries"]) >= max_requests:
                raise BudgetError("strict pilot request limit reached")
            status = self._status(state)
            if status["level"] == "paused":
                raise BudgetError("spending is paused")
            cap = status["capMicroUsd"]
            # Background (predictive) work may not touch the on-demand reserve.
            usable = cap - (usd_to_micro(self.config["monthlyCapUsd"] * self.config["onDemandReserveFraction"])
                            if background else 0)
            if micro > usd_to_micro(self.config["perJobCapUsd"]):
                raise BudgetError("job exceeds the per-job limit")
            if status["spentMicroUsd"] + status["reservedMicroUsd"] + micro > usable:
                raise BudgetError("monthly budget would be exceeded")
            if status["daySpentMicroUsd"] + micro > usd_to_micro(self.config["dailyCapUsd"]):
                raise BudgetError("daily budget would be exceeded")
            entry = {"ts": self.clock().isoformat(), "type": "reserve", "jobId": job_id,
                     "micro": micro, "logicalId": logical_id, "scope": scope}
            if self.run_id is not None:
                spent, reserved = self.run_totals(state)
                if spent + reserved + micro > self.run_cap_micro:
                    raise BudgetError("authorized corridor run spending limit would be exceeded")
                entry["runId"] = self.run_id
            state["entries"].append(entry)

    def commit(self, job_id, actual_micro, *, logical_id=None, checkpoint=None, uncertain=False, estimated=False):
        """Record real spend. An overrun is recorded honestly and pauses further spending."""
        if actual_micro < 0:
            raise ValueError("negative amount")
        with self._locked() as state:
            self._require_open_reservation(state, job_id)
            reservation = next(e for e in state["entries"] if e["type"] == "reserve" and e["jobId"] == job_id)
            logical_id = reservation.get("logicalId") or logical_id
            entry = {"ts": self.clock().isoformat(), "type": "commit",
                     "jobId": job_id, "micro": actual_micro, "logicalId": logical_id,
                     "uncertain": uncertain, "estimated": estimated}
            if checkpoint is not None:
                entry["checkpoint"] = checkpoint
            state["entries"].append(entry)
            status = self._status(state)
            held = reservation["micro"]
            if actual_micro > held:
                state["paused"] = "request exceeded reserved estimate"
            elif status["spentMicroUsd"] >= usd_to_micro(self.config["monthlyCapUsd"]):
                state["paused"] = "monthly cap reached"

    def request_checkpoint(self, logical_id):
        """Read paid result from the same atomic ledger entry that settled its cost."""
        for entry in reversed(self._read()["entries"]):
            if entry.get("logicalId") == logical_id and "checkpoint" in entry:
                return entry["checkpoint"]
        return None

    def release(self, job_id, *, logical_id=None):
        """Return an unused reservation (job failed before any paid call)."""
        with self._locked() as state:
            self._require_open_reservation(state, job_id)
            reservation = next(e for e in state["entries"] if e["type"] == "reserve" and e["jobId"] == job_id)
            logical_id = reservation.get("logicalId") or logical_id
            state["entries"].append({"ts": self.clock().isoformat(), "type": "release",
                                     "jobId": job_id, "micro": 0, "logicalId": logical_id})

    def pause(self, reason):
        with self._locked() as state:
            state["paused"] = reason

    def resume(self):
        with self._locked() as state:
            state["paused"] = None

    @staticmethod
    def _require_open_reservation(state, job_id):
        reserved = any(e["type"] == "reserve" and e["jobId"] == job_id for e in state["entries"])
        settled = any(e["type"] in ("commit", "release") and e["jobId"] == job_id for e in state["entries"])
        if not reserved or settled:
            raise BudgetError(f"{job_id} has no open reservation")


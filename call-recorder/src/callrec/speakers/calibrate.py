"""Score calibration on the user's own data (0.5.2).

A raw cosine score means different things for different people and devices: the same person through
two devices scores 0.36-0.66, two different people through the same kind of device up to 0.75. 0.5.1
compared it with fixed global thresholds, so a regular contact with dozens of confirmed samples was
"unsure" as often as a stranger.

What was measured (Teams-like harness: real wespeaker embeddings of 300+ diarized calls, 12 people incl.
near-identical "twins", profiles of K references from K calls across devices; equal-error rate of
same-person vs different-person scores, pooled over all people with ONE threshold):

==========================  ======  ======  ======  ======
method                       K=2     K=5     K=10    K=20
==========================  ======  ======  ======  ======
raw score (0.5.1)            30 %    23 %    19 %    13 %
z-norm (profile side)        30 %    22 %    19 %    15 %
AS-norm (both sides)         27 %    18 %    14 %    9 %
t-norm, 10 closest voices    26 %    17 %    12 %    8 %
per-person thresholds        30 %    23 %    18 %    13 %
max over device clusters     32 %    22 %    19 %    14 %
==========================  ======  ======  ======  ======

So the calibrated score is the **t-norm**: how far the voice's similarity to the person lies above its
similarity to the 10 closest *other* known voices, in units of their spread. As shipped, the cohort is the
other *profiles* of the installation (each scored like the person's own profile: the better of the weighted
centroid and the mean of the two closest references) - the confirmed voices of other people from the user's
own recordings through the same devices and the same Teams, so the channel effect cancels. A reference-level
cohort scored better above (the table) but inflates the score of strangers ("best of many profiles"); the
profile-level variant does not. Final measurement of exactly this code (14 people, 421 diarized voices incl.
two series of 60 calls of a mature installation, 8 random enrolments each, ``scratchpad/cal/final_eer.py``):

==========================  ======  ======  ======  ======
                             K=3     K=6     K=10    K=20
==========================  ======  ======  ======  ======
raw score (0.5.1)            30 %    21 %    17 %    12 %
t-norm (shipped)             26 %    17 %    13 %    10 %
==========================  ======  ======  ======  ======

At K=10: ``ACCEPT`` (1.0) rejects 14 % of the person's own voices and accepts 11 % of others; ``STRONG``
(2.0) accepts 0.9 % of others; ``REJECT`` (-0.5) puts 2 % of the person's own voices below it.
Per-person thresholds learned from leave-one-out scores and device-cluster scoring did not separate
better (too few samples per person for a stable tail estimate) and are not used for decisions; the
profile's **maturity** (enough confirmed samples from several device situations, recently) decides how
much a score may decide on its own.

Everything here is pure (numpy, no files); :class:`Calibrator` caches what one identification run needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import numpy as np

TOPK = 10  # cohort: the scores of the voice against the (up to) 10 closest OTHER profiles
SD_FLOOR = 0.05
MIN_COHORT = 4  # fewer other profiles: no calibration (the raw rules apply)
# thresholds on the calibrated scale, measured on the harness (profiles of 10 references: FRR/FAR)
ACCEPT = 1.0  # the voice is this person: FRR 14 % / FAR 11 % (K=10)
STRONG = 2.0  # ... on its own, without an invitation: FAR 1 %
REJECT = -0.5  # clearly NOT this person (only judged for a mature profile): own samples below in ~3 %
RIVAL_MARGIN = 1.5  # another known person clearly closer than the named one
# a known voice contradicting the invitation of somebody WITHOUT a profile: the best of many profiles is always
# somewhat above the rest, so only a very strong, outstanding match counts (measured: a stranger triggers it in
# 3-11 % of calls, a known colleague who came instead is caught in 16-42 %)
RIVAL_NO_PROFILE = 3.0
RIVAL_NO_PROFILE_MARGIN = 1.0
# an automatic sample agrees with another recording of the person when it is this far above its 10 closest
# references of other people (reference-level t-norm: FAR ~1 %)
CORROBORATE = 2.0
# maturity of a profile: confirmed (or corroborated) samples from different recordings, from more than one
# device situation (or many from one), and learned recently
MATURE_SAMPLES = 6
MATURE_DEVICES = 2
MATURE_SAMPLES_ONE_DEVICE = 10
DEVICE_CLUSTER_SIM = 0.75  # references closer than this are the same device/situation
RECENT_DAYS = 120


def _norm(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


@dataclass
class Refs:
    """The references of one profile (normalised) with their weights."""

    vecs: list[np.ndarray]
    weights: list[float]

    def __post_init__(self) -> None:
        self.vecs = [_norm(v) for v in self.vecs]
        self._mat = np.stack(self.vecs) if self.vecs else np.zeros((0, 1), np.float32)

    def centroid(self) -> np.ndarray:
        acc = np.zeros_like(self.vecs[0])
        for v, w in zip(self.vecs, self.weights, strict=True):
            acc += w * v
        return _norm(acc)

    def score(self, vec: np.ndarray, skip: int | None = None) -> float:
        """As :meth:`callrec.speakers.profiles.VoiceProfile.score`: the better of the weighted centroid and
        the mean of the two closest references (``skip``: leave one reference out)."""
        idx = [i for i in range(len(self.vecs)) if i != skip]
        if not idx:
            return 0.0
        v = _norm(vec)
        sims = self._mat[idx] @ v
        acc = np.zeros_like(v)
        for i in idx:
            acc += self.weights[i] * self.vecs[i]
        cen = float(_norm(acc) @ v)
        top = float(np.mean(np.sort(sims)[::-1][:2]))
        return max(cen, top)


def _top_stats(vals: np.ndarray, k: int = TOPK) -> tuple[float, float]:
    if vals.size == 0:
        return 0.0, 1.0
    top = np.sort(vals)[::-1][:k]
    return float(np.mean(top)), max(float(np.std(top)), SD_FLOOR)


# -- maturity ---------------------------------------------------------------------------------------------
def device_clusters(vecs: list[np.ndarray], sim: float = DEVICE_CLUSTER_SIM) -> int:
    """How many distinct "device/situation" groups the references form (greedy leader clustering)."""
    leaders: list[np.ndarray] = []
    for v in vecs:
        v = _norm(v)
        if not any(float(v @ lead) >= sim for lead in leaders):
            leaders.append(v)
    return len(leaders)


@dataclass
class Maturity:
    confirmed: int  # references you assigned/confirmed (+ corroborated automatic ones), distinct recordings
    corroborated: int
    devices: int
    recent: bool
    mature: bool

    def text(self) -> str:
        if self.mature:
            return (f"ausgereift: {self.confirmed} bestätigte Stimmproben aus {self.devices} Geräte-Situationen"
                    + (f", davon {self.corroborated} durch wiederholte Übereinstimmung bestätigt" if self.corroborated else ""))
        return f"lernt noch: {self.confirmed} bestätigte Stimmprobe(n), {self.devices} Geräte-Situation(en)"


def _age_days(at: str, now: datetime | None = None) -> float:
    try:
        t = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return 1e9
    now = now or datetime.now(UTC)
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return (now - t).total_seconds() / 86400


def corroborated_auto(profile: Any, cohort: list[np.ndarray], min_agree: int = 2) -> set[int]:
    """Indices of automatic ("sole"/"auto") references that agree with the profile's other references of
    *other* recordings: accepted by the calibrated score against them (the same person named by the
    invitation in several calls with mutually consistent voices). Such references count as confirmed for the
    maturity - the evidence the owner says exists - without a click. Needs a cohort to calibrate against."""
    from callrec.speakers.profiles import AUTO_SOURCES, USER_SOURCES

    contribs = list(profile.contributions)
    if len(cohort) < 5:
        return set()
    out: set[int] = set()
    cmat = np.stack([_norm(c) for c in cohort])
    for i, c in enumerate(contribs):
        if c.source not in AUTO_SOURCES or not c.recording:
            continue
        others = [d for j, d in enumerate(contribs) if j != i and d.recording and d.recording != c.recording
                  and d.source in (*USER_SOURCES, *AUTO_SOURCES)]
        if len(others) < min_agree:
            continue
        v = _norm(c.embedding)
        sims = sorted((float(_norm(d.embedding) @ v) for d in others), reverse=True)
        mt, st = _top_stats(cmat @ v)
        # at least min_agree other recordings of this person closer than the closest impostors by a clear margin
        if sum(1 for s in sims if (s - mt) / st >= CORROBORATE) >= min_agree:
            out.add(i)
    return out


def maturity(profile: Any, cohort: list[np.ndarray] | None = None, now: datetime | None = None) -> Maturity:
    from callrec.speakers.profiles import USER_SOURCES

    contribs = list(profile.contributions)
    corr = corroborated_auto(profile, cohort or [])
    confirmed_idx = [i for i, c in enumerate(contribs) if c.source in USER_SOURCES or c.source == "legacy" or i in corr]
    recs = {contribs[i].recording or f"_{i}" for i in confirmed_idx}
    n = len(recs) + sum(min(int(round(contribs[i].weight)), 5) - 1 for i in confirmed_idx
                        if contribs[i].source == "legacy")
    dev = device_clusters([contribs[i].embedding for i in confirmed_idx]) if confirmed_idx else 0
    recent = any(_age_days(c.at, now) <= RECENT_DAYS for c in contribs)
    mature = recent and n >= MATURE_SAMPLES and (dev >= MATURE_DEVICES or n >= MATURE_SAMPLES_ONE_DEVICE)
    return Maturity(n, len(corr), dev, recent, mature)


# -- per identification run ---------------------------------------------------------------------------------
class Calibrator:
    """Calibrated scores of voices against the profiles of one identification run: t-norm against the other
    profiles (each scored the same way), see the module doc."""

    def __init__(self, profiles: list[Any], ignore_recording: str = "") -> None:
        self.ignore = ignore_recording
        self.profiles = {p.id: p for p in profiles}
        self._refs: dict[str, Refs] = {}
        for p in profiles:
            cs = [c for c in p.contributions if not (ignore_recording and c.recording == ignore_recording)
                  and c.embedding.size]
            if cs:
                self._refs[p.id] = Refs([c.embedding for c in cs], [c.weight for c in cs])
        self._maturity: dict[str, Maturity] = {}
        self._raw: dict[bytes, dict[str, float]] = {}  # voice -> raw score per profile (one voice, many questions)

    def cohort(self, pid: str) -> list[np.ndarray]:
        """References of everybody else (for the maturity's corroboration)."""
        return [v for q, r in self._refs.items() if q != pid for v in r.vecs]

    def usable(self, pid: str) -> bool:
        return pid in self._refs and sum(1 for q in self._refs if q != pid) >= MIN_COHORT

    def maturity(self, pid: str) -> Maturity:
        if pid not in self._maturity:
            self._maturity[pid] = maturity(self.profiles[pid], self.cohort(pid))
        return self._maturity[pid]

    def mature(self, pid: str) -> bool:
        return pid in self.profiles and self.usable(pid) and self.maturity(pid).mature

    def _raws(self, vec: np.ndarray) -> dict[str, float]:
        v = _norm(vec)
        key = v.tobytes()
        if key not in self._raw:
            self._raw[key] = {q: r.score(v) for q, r in self._refs.items() if r.vecs[0].size == v.size}
        return self._raw[key]

    def score(self, pid: str, vec: np.ndarray | None) -> float | None:
        """Calibrated (t-norm) score of ``vec`` for profile ``pid``; None = no calibration possible."""
        if vec is None or not self.usable(pid):
            return None
        raws = self._raws(vec)
        if pid not in raws:
            return None
        return self.normalise(pid, raws[pid], vec)

    def normalise(self, pid: str, raw: float, vec: np.ndarray) -> float:
        """``raw`` (a score of ``vec`` for ``pid``, e.g. leaving one recording out) on the calibrated scale."""
        raws = self._raws(vec)
        mt, st = _top_stats(np.array([x for q, x in raws.items() if q != pid]))
        return (raw - mt) / st

    def describe(self, pid: str, vec: np.ndarray | None) -> dict[str, Any]:
        s = self.score(pid, vec)
        if s is None:
            return {}
        m = self.maturity(pid)
        return {"calibrated": round(s, 2), "mature": m.mature, "samples": m.confirmed, "devices": m.devices}

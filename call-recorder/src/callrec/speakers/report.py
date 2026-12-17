"""Why were questions still asked? An aggregate analysis over the user's own recordings (0.5.2).

``callrec speakers report`` (and the card "Auswertung" in the profile manager) looks at the last N
recordings - the stored decision records in meta.json (kept even after the speaker data was deleted)
and, where the speaker data still exists, the cached embeddings - and answers:

* how many remote voices were named automatically, flagged for confirmation, left open, hidden as a
  fragment or as "your own voice" - broken down by the reason (no calendar event, more than one other
  expected participant, no profile, below the threshold by how much, margin, an uninvited profile close,
  too little speech, fragment, own-voice suspicion, stale calendar), separately for calls with exactly
  one other expected participant;
* the participant-count distribution and how many entries were rooms / declined / optional;
* per regular contact: confirmed samples, maturity, the same-person score distribution (leave one
  recording out, raw and calibrated), how often recognised vs. asked vs. corrected;
* a replay on the cached embeddings: what the old rule (0.5.1, "bei Unsicherheit") and the new default
  ("nur bei Widerspruch") decide today - questions per recording before and after, and voices that were
  hidden as "your own voice" and are now offered/named;
* recordings whose calendar event is from another day (the stale-calendar bug fixed in 0.5.1).

Nothing of the content leaves: no audio, no text, no embeddings, no titles or folder names. Names
appear as "Person n" unless ``include_names`` is set.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

FORMAT = "callrec-speaker-report-1"


# -- one stored decision -> a reason bucket -------------------------------------------------------------------
def reason_bucket(d: dict[str, Any]) -> str:
    """The reason a voice was not named / was flagged, as a short key (stable across versions)."""
    dec = str(d.get("decision", ""))
    text = str(d.get("reason") or "")
    if dec == "blocked":
        if "eigene Stimme" in text:
            return "own_voice"
        if "Fragment" in text:
            return "fragment"
        return "blocked"
    if dec == "mismatch":
        return "profile_mismatch"
    if dec == "guard":
        return "participant_close" if d.get("participant_rival") else "uninvited_close"
    if dec == "duplicate":
        return "duplicate"
    if dec == "never":
        return "never_mode"
    if dec == "named":
        if not d.get("confirm"):
            return ""
        sc = d.get("score")
        if sc is None:
            return "flag_no_voice_evidence"
        if (d.get("params") or {}) and any(c.get("kind") == "other" and isinstance(c.get("score"), (int, float))
                                           and c["score"] >= float(sc) - 0.06 for c in d.get("candidates") or []):
            return "flag_uninvited_close"
        if any(not c.get("score") and c.get("expected") and c.get("profile") == "none"
               for c in d.get("candidates") or []):
            return "flag_unprofiled_alternative"
        return "flag_score_below"
    for key, bucket in (("keine Teilnehmerliste", "no_participants"), ("zu wenig Sprache", "too_little_speech"),
                        ("kein Stimmprofil", "no_profile"), ("keine Stimmmerkmale", "no_embedding"),
                        ("keine sichere Übereinstimmung", "below_threshold"), ("nicht eindeutig", "margin"),
                        ("klingt eher wie", "uninvited_close"), ("nie automatisch", "never_mode"),
                        ("alle Teilnehmenden mit Stimmprofil", "all_profiled_taken")):
        if key in text:
            return bucket
    return "other"


REASON_TEXT = {
    "no_participants": "keine Teilnehmerliste (kein Termin verknüpft)",
    "too_little_speech": "zu wenig Sprache",
    "no_profile": "kein Stimmprofil der Teilnehmenden",
    "no_embedding": "keine Stimmmerkmale",
    "below_threshold": "Ähnlichkeit unter der Schwelle",
    "margin": "nicht eindeutig (zu geringer Abstand)",
    "uninvited_close": "nicht eingeladene bekannte Stimme ähnlich",
    "participant_close": "Stimme passt zu einer anderen Person der Einladung (abgesagt/optional)",
    "never_mode": "„nie automatisch“ eingestellt",
    "all_profiled_taken": "alle Teilnehmenden mit Profil schon vergeben",
    "profile_mismatch": "Stimme passt nicht zum Profil der eingeladenen Person",
    "duplicate": "ähnelt einer schon benannten Stimme",
    "own_voice": "als „eigene Stimme“ ausgeblendet",
    "fragment": "kurzes Fragment",
    "blocked": "ausgeblendet",
    "flag_no_voice_evidence": "benannt, aber nachgefragt: ohne Stimmprofil (nur Einladung/Ausschluss)",
    "flag_uninvited_close": "benannt, aber nachgefragt: nicht eingeladene Stimme ähnlich",
    "flag_unprofiled_alternative": "benannt, aber nachgefragt: eingeladene Person ohne Profil wäre möglich",
    "flag_score_below": "benannt, aber nachgefragt: Ähnlichkeit unter confirm_below",
    "other": "sonstiges",
}


def _local_date(value: Any) -> str:
    try:
        return datetime.fromisoformat(str(value)).astimezone().date().isoformat()
    except (TypeError, ValueError):
        return ""


def stale_event(meta: dict[str, Any]) -> bool:
    """The recording carries a calendar event of another day (0.5.1 stale-calendar bug), or one whose time does
    not overlap the recording at all."""
    ev = meta.get("event")
    rec = meta.get("recording") or {}
    if not isinstance(ev, dict) or not ev.get("start") or not rec.get("started_at"):
        return False
    try:
        es, ee = datetime.fromisoformat(str(ev["start"])), datetime.fromisoformat(str(ev.get("end") or ev["start"]))
        rs = datetime.fromisoformat(str(rec["started_at"]))
    except ValueError:
        return False
    if es.astimezone().date() != rs.astimezone().date():
        return True
    dur = float(rec.get("duration_s") or 0.0)
    from datetime import timedelta

    re_ = rs + timedelta(seconds=dur)
    margin = timedelta(minutes=30)
    return ee < rs - margin or es > re_ + margin


def _q(xs: list[float]) -> list[float]:
    return [round(float(x), 3) for x in np.quantile(xs, [0.05, 0.25, 0.5, 0.75])] if xs else []


# -- per contact ------------------------------------------------------------------------------------------------
def contact_stats(profiles: list[Any], cal: Any) -> list[dict[str, Any]]:
    from callrec.speakers.calibrate import Refs
    from callrec.speakers.profiles import AUTO_HOW, USER_SOURCES

    out = []
    for p in profiles:
        contribs = [c for c in p.contributions if c.embedding.size]
        same_raw: list[float] = []
        same_cal: list[float] = []
        recs = sorted({c.recording for c in contribs if c.recording})
        for r in recs:
            rest = [c for c in contribs if c.recording != r]
            mine = [c for c in contribs if c.recording == r]
            if not rest:
                continue
            refs = Refs([c.embedding for c in rest], [c.weight for c in rest])
            for c in mine:
                s = refs.score(c.embedding)
                same_raw.append(s)
                if cal is not None and cal.usable(p.id):
                    same_cal.append(cal.normalise(p.id, s, c.embedding))
        hist: dict[tuple[str, str], dict[str, Any]] = {}
        for h in p.history:
            if isinstance(h, dict):
                hist[(str(h.get("recording", "")), str(h.get("speaker", "")))] = h
        how = Counter(str(h.get("how", "")) for h in hist.values())
        m = cal.maturity(p.id) if cal is not None and p.id in cal.profiles else None
        out.append({
            "name": p.name, "references": len(contribs),
            "confirmed": sum(1 for c in contribs if c.source in USER_SOURCES),
            "by_source": dict(Counter(c.source for c in contribs)),
            "mature": bool(m.mature) if m else None, "maturity_samples": m.confirmed if m else None,
            "corroborated": m.corroborated if m else None, "device_situations": m.devices if m else None,
            "same_person_raw_q05_q25_q50_q75": _q(same_raw), "same_person_calibrated_q05_q25_q50_q75": _q(same_cal),
            "recognised": sum(v for k, v in how.items() if k in AUTO_HOW),
            "confirmed_after_question": how.get("confirmed", 0), "named_by_you": how.get("manual", 0),
            "corrected": how.get("corrected", 0),
        })
    return sorted(out, key=lambda r: -int(r["references"]))


# -- replay ---------------------------------------------------------------------------------------------------
def _outcome_counts(speakers: dict[str, Any], decisions: dict[str, Any], min_named: float,
                    speech: dict[str, float]) -> dict[str, Any]:
    c: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    for sid, s in speakers.items():
        if sid in ("ME", "UNK") or s.source in ("manual", "self_echo", "self"):
            continue
        if s.minor:
            c["fragment"] += 1
            continue
        d = decisions.get(sid) or {}
        if d.get("decision") == "blocked":
            c["own_voice" if "eigene Stimme" in str(d.get("reason", "")) else "blocked"] += 1
            reasons[reason_bucket(d)] += 1
            continue
        if speech.get(sid, 0.0) < min_named:
            continue
        if s.name and s.source == "auto":
            if s.needs_confirmation:
                c["flagged"] += 1
                reasons[reason_bucket({**d, "confirm": True})] += 1
            else:
                c["auto"] += 1
        else:
            c["open"] += 1
            reasons[reason_bucket(d)] += 1
    c["question"] = int(c["flagged"] + c["open"] > 0)
    return {"counts": dict(c), "reasons": dict(reasons)}


def replay(pipeline: Any, rec: Any) -> dict[str, Any] | None:
    """What the old (0.5.1) and the new default rule decide for this recording today - reads only."""
    from callrec.speakers.diarize import speech_seconds

    try:
        embs, _model = rec.load_embeddings()
        if not embs:
            return None
        turns, emb, model_id, carried, _info = pipeline.plan_bound(rec)
    except (OSError, ValueError, KeyError):
        return None
    speech = speech_seconds(turns)
    out: dict[str, Any] = {}
    for policy in ("uncertain", "contradiction"):
        cfg = copy.deepcopy(pipeline.cfg)
        cfg.speakers.ask_policy = policy
        p2 = type(pipeline)(cfg, pipeline.c)
        p2.readonly_signals = True
        sp, ident, _learn = p2.compute_identification(rec, (turns, emb, model_id, copy.deepcopy(carried)))
        out["old" if policy == "uncertain" else "new"] = _outcome_counts(
            sp, ident.get("decisions") or {}, cfg.speakers.min_named_speech_s, speech)
    return out


# -- the whole report -------------------------------------------------------------------------------------------
def build(recordings_root: Path, store: Any, cfg: Any, last: int = 50, include_names: bool = False,
          pipeline: Any = None) -> dict[str, Any]:
    from callrec import __version__
    from callrec.recording import list_recordings
    from callrec.speakers.calibrate import Calibrator

    recs = []
    for rec in list_recordings(recordings_root):
        try:
            meta = rec.load_meta()
        except (OSError, ValueError):
            continue
        ident = (meta.get("processing") or {}).get("identification")
        if isinstance(ident, dict) and ident.get("decisions") is not None:
            recs.append((str((meta.get("recording") or {}).get("started_at") or ""), rec, meta, ident))
    recs.sort(key=lambda t: t[0])
    recs = recs[-last:] if last > 0 else recs
    names: set[str] = set()
    totals: dict[str, Counter[str]] = {"all": Counter(), "two_person": Counter(), "other": Counter()}
    reasons: dict[str, Counter[str]] = {"all": Counter(), "two_person": Counter(), "other": Counter()}
    below_by: list[float] = []
    part_dist: Counter[str] = Counter()
    kinds: Counter[str] = Counter()
    stale_dates: Counter[str] = Counter()
    rows = []
    replay_sum = {"recordings": 0, "old_questions": 0, "new_questions": 0, "old_open": 0, "new_open": 0,
                  "old_flagged": 0, "new_flagged": 0, "old_own_voice": 0, "new_own_voice": 0,
                  "two_person_recordings": 0, "two_person_old_questions": 0, "two_person_new_questions": 0}
    for _at, rec, meta, ident in recs:
        expected = int(ident.get("expected") or 0)
        group = "two_person" if expected == 1 else "other"
        part_dist[str(ident.get("participants") or 0) + "/" + str(expected)] += 1
        for k in ident.get("participant_kinds") or []:
            kinds[str(k.get("why") or "erwartet")] += 1
        stale = stale_event(meta)
        if stale:
            stale_dates[_local_date((meta.get("recording") or {}).get("started_at"))] += 1
        try:
            speakers = rec.load_speakers()
        except (OSError, ValueError):
            speakers = {}
        decisions = ident.get("decisions") or {}
        for p in meta.get("participants") or []:
            for k in ("name", "email"):
                if p.get(k):
                    names.add(str(p[k]))
        row_c: Counter[str] = Counter()
        for sid, d in decisions.items():
            s = speakers.get(sid)
            dec = str(d.get("decision", ""))
            if dec == "manual" or (s is not None and s.source in ("manual", "self_echo") and dec == ""):
                continue
            if dec == "named":
                st = "flagged" if d.get("confirm") else "auto"
            elif dec == "blocked":
                st = "own_voice" if "eigene Stimme" in str(d.get("reason", "")) else "fragment"
            else:
                st = "open"
            row_c[st] += 1
            b = reason_bucket(d)
            if b:
                for g in ("all", group):
                    reasons[g][b] += 1
            if b == "below_threshold":
                cands = [c for c in d.get("candidates") or [] if isinstance(c.get("score"), (int, float))
                         and c.get("kind") != "other"]
                thr = (d.get("params") or {}).get("threshold")
                if cands and isinstance(thr, (int, float)):
                    below_by.append(round(float(thr) - float(cands[0]["score"]), 3))
            for c in d.get("candidates") or []:
                if c.get("name"):
                    names.add(str(c["name"]))
        has_event = bool(meta.get("event"))
        for g in ("all", group):
            totals[g]["recordings"] += 1
            totals[g]["no_event"] += 0 if has_event else 1
            totals[g]["stale_event"] += int(stale)
            totals[g]["with_question"] += int(row_c["open"] + row_c["flagged"] > 0)
            for k, v in row_c.items():
                totals[g][k] += v
        rp = replay(pipeline, rec) if pipeline is not None else None
        if rp is not None:
            replay_sum["recordings"] += 1
            o, n = rp["old"]["counts"], rp["new"]["counts"]
            replay_sum["old_questions"] += o.get("question", 0)
            replay_sum["new_questions"] += n.get("question", 0)
            for k in ("open", "flagged", "own_voice"):
                replay_sum[f"old_{k}"] += o.get(k, 0)
                replay_sum[f"new_{k}"] += n.get(k, 0)
            if group == "two_person":
                replay_sum["two_person_recordings"] += 1
                replay_sum["two_person_old_questions"] += o.get("question", 0)
                replay_sum["two_person_new_questions"] += n.get("question", 0)
        rows.append({"recording": hashlib.sha256(rec.uid.encode()).hexdigest()[:10],
                     "date": _local_date((meta.get("recording") or {}).get("started_at")),
                     "participants": ident.get("participants"), "expected": expected, "calendar_event": has_event,
                     "stale_event": stale, "policy": ident.get("policy", "uncertain (bis 0.5.1)"),
                     "voices": dict(row_c), "replay": rp})
    profiles = store.all_profiles()
    for p in profiles:
        names.add(p.name)
        names.update(a.get("name", "") for a in p.aliases)
    cal = Calibrator(profiles)
    data: dict[str, Any] = {
        "format": FORMAT, "app_version": __version__, "recordings_analysed": len(recs),
        "policy_now": getattr(getattr(cfg, "speakers", None), "ask_policy", ""),
        "totals": {g: dict(c) for g, c in totals.items()},
        "reasons": {g: dict(c.most_common()) for g, c in reasons.items()},
        "below_threshold_by": {"n": len(below_by), "median": float(np.median(below_by)) if below_by else None,
                               "max": max(below_by) if below_by else None},
        "participants_expected_distribution": dict(part_dist.most_common()),
        "participant_kinds": dict(kinds.most_common()),
        "stale_calendar_recordings_by_date": dict(sorted(stale_dates.items())),
        "replay": replay_sum,
        "contacts": contact_stats(profiles, cal),
        "recordings": rows,
        "names_included": include_names,
    }
    if not include_names:
        from callrec.speakers.diagnostics import anonymise

        data = anonymise(data, names)
    return data


def text_lines(data: dict[str, Any]) -> list[str]:
    """The report in a few German lines (CLI, both UIs)."""
    t = data["totals"]
    out = [f"Ausgewertet: {data['recordings_analysed']} Aufnahmen (gespeicherte Entscheidungen)."]
    for g, label in (("all", "Alle Gespräche"), ("two_person", "Gespräche zu zweit (eine weitere erwartete Person)"),
                     ("other", "Übrige Gespräche")):
        c = t.get(g) or {}
        if not c.get("recordings"):
            continue
        out.append(f"{label}: {c.get('recordings', 0)} Aufnahmen, davon {c.get('with_question', 0)} mit Rückfrage; "
                   f"Stimmen: {c.get('auto', 0)} automatisch, {c.get('flagged', 0)} zur Bestätigung markiert, "
                   f"{c.get('open', 0)} offen, {c.get('own_voice', 0)} als eigene Stimme ausgeblendet, "
                   f"{c.get('fragment', 0)} Fragmente; ohne Termin: {c.get('no_event', 0)}, Termin eines anderen "
                   f"Tages: {c.get('stale_event', 0)}.")
        rs = (data["reasons"].get(g) or {})
        if rs:
            out.append("  Gründe: " + "; ".join(f"{REASON_TEXT.get(k, k)} {v}×" for k, v in rs.items()))
    if data["participants_expected_distribution"]:
        out.append("Teilnehmende/erwartet je Aufnahme: " + ", ".join(
            f"{k}: {v}×" for k, v in data["participants_expected_distribution"].items()))
    if data["participant_kinds"]:
        out.append("Art der Einträge: " + ", ".join(f"{k}: {v}" for k, v in data["participant_kinds"].items()))
    if data["stale_calendar_recordings_by_date"]:
        out.append("Aufnahmen mit Termin eines anderen Tages (Kalenderfehler bis 0.5.1): " + ", ".join(
            f"{k}: {v}" for k, v in data["stale_calendar_recordings_by_date"].items())
                   + " – reparieren: „Termine neu zuordnen“.")
    r = data["replay"]
    if r["recordings"]:
        out.append(f"Nachgerechnet mit den heutigen Profilen ({r['recordings']} Aufnahmen mit Sprecherdaten): "
                   f"Rückfragen bisherige Regel {r['old_questions']}, neue Regel {r['new_questions']}"
                   + (f"; zu zweit {r['two_person_old_questions']} → {r['two_person_new_questions']} von "
                      f"{r['two_person_recordings']}" if r["two_person_recordings"] else "")
                   + f"; als eigene Stimme ausgeblendet {r['old_own_voice']} → {r['new_own_voice']}.")
    for c in data["contacts"][:15]:
        out.append(f"{c['name']}: {c['confirmed']} bestätigte von {c['references']} Stimmproben"
                   + (", ausgereift" if c.get("mature") else "") + f"; erkannt {c['recognised']}×, nachgefragt "
                   f"{c['confirmed_after_question']}×, selbst benannt {c['named_by_you']}×, korrigiert {c['corrected']}×"
                   + (f"; Ähnlichkeit gleiche Person (Median) {c['same_person_raw_q05_q25_q50_q75'][2]:.2f}"
                      if c["same_person_raw_q05_q25_q50_q75"] else ""))
    return out


def default_path(base: Path | None = None) -> Path:
    from callrec import paths

    folder = base or paths.data_dir() / "diagnostics"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"sprechererkennung-auswertung-{datetime.now():%Y%m%d-%H%M}.json"


def export(data: dict[str, Any], out: Path) -> Path:
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return out

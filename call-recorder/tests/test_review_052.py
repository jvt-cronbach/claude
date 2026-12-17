"""0.5.2 review: regressions found in the independent review of 0.5.2 (own words kept by the echo removal,
participant-only naming with a participant list, other invitees in a "two-person" call, ...)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from callrec.models import AsrResult, AsrSegment, Person, SpeakerTurn, Word
from callrec.speakers import leakage
from callrec.speakers.calibrate import Calibrator
from callrec.speakers.identify import Params, Voice, build_candidates, identify
from callrec.speakers.profiles import PlainFilePersistence, ProfileStore
from tests.test_speakers_052 import envelopes, mature_store, voice


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    return ProfileStore(PlainFilePersistence(tmp_path / "vp.json"))


def _asr(words: list[tuple[float, str]], dur: float = 0.5) -> AsrResult:
    return AsrResult("de", 40, [AsrSegment(t, t + dur, w, [Word(t, t + dur, " " + w)]) for t, w in words])


def _loud(mic: np.ndarray, start: float, end: float) -> None:
    """Your own voice on the microphone at your normal speaking level."""
    mic[int(start / 0.02):int(end / 0.02)] = 0.15


# -- echo removal must never delete your own words ---------------------------------------------------------------
def test_echo_removal_keeps_own_words_that_match_remote_words():
    mic, rem, turns = envelopes("echo")
    # the other side (S1, 0-15 s, audible on the mic at -20 dB) says "genau", "Dienstag", "Lieferung", "passt"
    remote = [(3.0, "genau"), (6.0, "dienstag"), (8.0, "lieferung"), (11.0, "passt")]
    # you: "genau" 0.9 s later (both say it), "Dienstag" at the same time (double talk), "passt" repeated 1.2 s
    # later - all at your speaking level; "lieferung" is only the quiet leaked copy (60 ms later)
    for t in (3.9, 6.0, 12.2):
        _loud(mic, t, t + 0.5)
    mine = [(3.9, "genau"), (6.0, "dienstag"), (8.06, "lieferung"), (12.2, "passt")]
    rep = leakage.analyse(mic, rem, turns)
    assert rep.kind("S1") == "echo" and rep.own_level_db is not None

    def ok(sid: str) -> bool:
        return True

    drop = leakage.leaked_mic_words(_asr(mine), _asr(remote), turns, ok, mic_db=leakage.to_db(mic),
                                    own_level_db=rep.own_level_db)
    kept = [s.text for s in leakage.without_words(_asr(mine), drop).segments]
    assert kept == ["genau", "dienstag", "passt"]  # only the leaked copy went
    assert drop == {(2, 0)}


def test_echo_removal_without_a_measurement_removes_nothing():
    """Old recordings without envelopes / without your speaking level: the mic transcript stays as it is."""
    words = [(3.0, "genau"), (6.0, "lieferung")]
    assert leakage.leaked_mic_words(_asr(words), _asr(words), [SpeakerTurn(0, 15, "S1")], lambda sid: True) == set()
    mic, _rem, _t = envelopes("echo")
    assert leakage.leaked_mic_words(_asr(words), _asr(words), [SpeakerTurn(0, 15, "S1")], lambda sid: True,
                                    mic_db=leakage.to_db(mic), own_level_db=None) == set()


# -- participant-only rule -----------------------------------------------------------------------------------------
def test_known_voice_rule_never_names_a_non_participant_when_the_call_has_a_list(store: ProfileStore):
    """An invitation whose only other entry cannot be a voice (a meeting room): has_participants is False, but the
    call HAS a participant list - a known voice from outside it must not be named automatically."""
    mature_store(store)
    cands, others = build_candidates([], [], store.all_profiles(), [])
    cal = Calibrator(store.all_profiles(), ignore_recording="now")
    v = [Voice("S1", voice("anna"), 40.0)]
    with_list = identify(v, cands, others, Params(), recording="now", cal=cal, has_participants=False,
                         participant_list=True)["S1"]
    assert with_list.name == "" and "known_voice" not in with_list.explain
    adhoc = identify(v, cands, others, Params(), recording="now", cal=cal, has_participants=False)["S1"]
    # without any list: never a name either (names only for participants) - the profile is pre-selected
    assert adhoc.name == "" and adhoc.preselect == "Anna" and adhoc.explain.get("known_voice") == "Anna"


def test_two_person_rule_yields_to_a_declined_participant_whose_profile_matches(store: ProfileStore):
    """Frida (accepted, no profile) and Bernd (declined, mature profile) are invited; Bernd comes and speaks.
    0.5.2 as written named the voice "Frida" without asking and taught a new "Frida" profile Bernd's voice; now it
    is a question with Bernd suggested."""
    mature_store(store)
    frida, bernd = Person("Frida", "frida@firma.de"), Person("Bernd", "bernd@firma.de")
    cands, others = build_candidates([frida, bernd], [frida], store.all_profiles(), [])
    cal = Calibrator(store.all_profiles(), ignore_recording="now")
    o = identify([Voice("S1", voice("bernd"), 40.0)], cands, others, Params(), recording="now", cal=cal)["S1"]
    assert o.name == "" and o.learn == "" and o.preselect == "Frida"  # a question, never a silent name
    assert o.suggestion is not None and o.suggestion[0] == "Bernd" and "ebenfalls auf der Einladung" in o.why
    # "bei Unsicherheit" stays exactly 0.5.1: the invitee's name, flagged for confirmation
    old = identify([Voice("S1", voice("bernd"), 40.0)], cands, others, Params(policy="uncertain"), recording="now",
                   cal=cal)["S1"]
    assert old.name == "Frida" and old.rule == "single" and old.confirm


def test_two_person_rule_with_other_invitees_asks_without_voice_evidence(store: ProfileStore):
    """Another invitee (declined / optional) without a profile might have come instead: not a plain two-person
    call - named after the expected person, but confirmed once (policy "nur bei Widerspruch")."""
    mature_store(store)
    frida, gustav = Person("Frida", "frida@firma.de"), Person("Gustav", "gustav@firma.de")
    cands, others = build_candidates([frida, gustav], [frida], store.all_profiles(), [])
    cal = Calibrator(store.all_profiles(), ignore_recording="now")
    o = identify([Voice("S1", voice("frida"), 40.0)], cands, others, Params(), recording="now", cal=cal)["S1"]
    assert o.name == "Frida" and o.rule == "single" and o.confirm and "weitere Eingeladene" in o.why
    plain, _ = build_candidates([frida], [frida], store.all_profiles(), [])
    o2 = identify([Voice("S1", voice("frida"), 40.0)], plain, others, Params(), recording="now", cal=cal)["S1"]
    assert o2.name == "Frida" and not o2.confirm  # the plain two-person call is still named without asking
    never = identify([Voice("S1", voice("frida"), 40.0)], cands, others, Params(policy="never"), recording="now",
                     cal=cal)["S1"]
    assert never.name == "Frida" and not never.confirm


# -- suspend during a recording ----------------------------------------------------------------------------------
def test_sleep_cut_never_before_the_last_awake_health_check_after_a_clock_correction(tmp_path: Path):
    """The wall clock is corrected backwards on wake-up (time sync): "now minus slept" lies before audio that was
    demonstrably recorded - the cut must not remove it."""
    from datetime import timedelta

    from tests.test_sleep_052 import _fake_result, _start

    ctl, c = _start(tmp_path)
    rec = ctl.current
    c.run(600.0)
    ctl.tick()
    c.run(2.0)
    c.sleep(5000.0)
    c.wall -= timedelta(seconds=120.0)  # time sync after the wake-up
    _fake_result(ctl, 5602.0)
    ctl.tick()
    assert not ctl.is_recording
    meta = rec.load_meta()["recording"]
    assert 600.0 <= meta["cut_at_s"] <= 605.0


# -- "Termine neu zuordnen" ----------------------------------------------------------------------------------------
def test_rebind_keeps_hand_entered_participants_and_own_choices(store: ProfileStore, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch):
    from datetime import timedelta
    from types import SimpleNamespace

    from callrec import paths
    from callrec.models import CalendarEvent
    from callrec.review import set_participants
    from callrec.speakers import rebind
    from tests.test_pipeline import recording_with_voices

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "data")
    rec = recording_with_voices(tmp_path / "s", 760, 770)
    start = rec.started_at()
    assert start is not None
    monday = start - timedelta(days=2)
    stale = CalendarEvent("ev-mon", "Montagsrunde", monday, monday + timedelta(hours=1),
                          attendees=[Person("Alt, Anna", "anna@firma.de")])
    rec.update_meta(["event"], stale.to_dict())
    # entered by hand at the start ("manual") - the user's own data
    set_participants(rec, [*stale.participants(), Person("Gast, Gerd", "gerd@extern.de", "manual")])
    right = CalendarEvent("ev-now", "Kunde Karl", start - timedelta(minutes=5), start + timedelta(minutes=30),
                          attendees=[Person("Kunde, Karl", "karl@kunde.de")])
    cal = SimpleNamespace(events_for_recording=lambda s, e: [right])
    rp = rebind.plan([rec], cal, start.date() - timedelta(days=1), start.date())
    rebind.apply(store, rp, lambda r: None)
    names = [p["name"] for p in rec.load_meta()["participants"]]
    assert names == ["Kunde, Karl", "Gast, Gerd"]
    # an event the user assigned on purpose ("Termin zuordnen") is never overridden
    rec.update_meta(["event"], stale.to_dict())
    rec.update_meta(["event_assigned"], {"at": "", "event_id": "ev-mon", "by": "user"})
    rp2 = rebind.plan([rec], cal, start.date() - timedelta(days=1), start.date())
    assert rp2.changes == [] and any("selbst zugeordnet" in n for n in rp2.notes)
    # a recording reduced by the retention is left alone
    rec.update_meta(["event_assigned"], None)
    rec.update_meta(["retention"], {"removed": "audio_transcript", "at": ""})
    rp3 = rebind.plan([rec], cal, start.date() - timedelta(days=1), start.date())
    assert rp3.changes == [] and any("gelöscht" in n for n in rp3.notes)


# -- the anonymised report -------------------------------------------------------------------------------------------
def test_report_anonymisation_never_touches_the_keys(store: ProfileStore, tmp_path: Path):
    """A short name ("Ed", "Ana", "Max") is also part of field names ("expected", "recordings_analysed",
    "max"): replacing it everywhere broke the report ("Auswertung" failed with a KeyError)."""
    import json

    from callrec.review import set_participants
    from callrec.speakers import report
    from tests.test_pipeline import make_pipeline, recording_with_voices, short_cfg

    root = tmp_path / "recs"
    cfg = short_cfg()
    pipeline, _, _ = make_pipeline(store, cfg=cfg)
    r1 = recording_with_voices(root, 760, 770)
    set_participants(r1, [Person("Ed", "ed@kunde.de"), Person("Ana", "")])
    pipeline.run(r1)
    data = report.build(root, store, cfg, last=10, include_names=False, pipeline=pipeline)
    assert {"recordings_analysed", "participants_expected_distribution", "below_threshold_by"} <= set(data)
    assert "max" in data["below_threshold_by"]
    assert report.text_lines(data)
    text = json.dumps(data, ensure_ascii=False)
    assert "ed@kunde.de" not in text and '"Ed"' not in text and '"Ana"' not in text


# -- cached envelopes ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("content", [b"", b"PK\x03\x04garbage", b"\x93NUMPYxx"])
def test_corrupt_envelopes_are_treated_as_missing(tmp_path: Path, content: bytes):
    """An empty or truncated envelopes.npz (write cut off) made the speaker recognition fail (EOFError /
    BadZipFile were not caught)."""
    from callrec.recording import Recording

    rec = Recording(tmp_path / "r")
    rec.data_dir.mkdir(parents=True)
    rec.envelopes_path.write_bytes(content)
    assert rec.load_envelopes() is None


def test_envelopes_of_the_wrong_shape_are_ignored(tmp_path: Path):
    from callrec.recording import Recording

    rec = Recording(tmp_path / "r")
    rec.data_dir.mkdir(parents=True)
    np.savez(rec.envelopes_path, mic=np.zeros(3, np.float16), remote=np.zeros((2, 2), np.float16))
    assert rec.load_envelopes() is None
    rec.save_envelopes(np.full(200, 0.1, np.float32), np.full(150, 0.01, np.float32))
    env = rec.load_envelopes()
    assert env is not None and env[0].size == 200 and abs(float(env[0][0]) - 0.1) < 1e-3


# -- presets saved by 0.5.1 --------------------------------------------------------------------------------------
def test_old_preset_with_the_default_confirm_below_gives_no_recurring_notice():
    """save_preset wrote speakers.confirm_below = 0.75 into every preset up to 0.5.1; 0.5.2 forbids the key in
    presets - the old default must be dropped silently (else a "Konfiguration" notice at every start)."""
    from callrec.config import Config, apply_preset

    out = apply_preset(Config(), {"speakers": {"confirm_below": 0.75, "match_threshold": 0.5}}, "p")
    assert out.warnings == [] and out.speakers.match_threshold == 0.5
    changed = apply_preset(Config(), {"speakers": {"confirm_below": 0.3}}, "p")
    assert changed.speakers.confirm_below == 0.75 and any("confirm_below" in w for w in changed.warnings)


# -- "Anhören": looked-up voices only while a dialog for the recording is open --------------------------------------
def test_looked_up_sample_is_not_served_once_no_dialog_is_open(store: ProfileStore, tmp_path: Path):
    from types import SimpleNamespace

    from callrec.ui import bridge as B
    from callrec.ui.dto import speaker_review
    from callrec.ui.webdialogs import SampleClips
    from tests.test_speakers_052 import _processed_recording

    rec = _processed_recording(tmp_path, store)
    api = object.__new__(B.Bridge)
    broker = SimpleNamespace(open_dialogs=lambda: [{"kind": "review", "data": {"id": rec.folder.name}}])
    core = SimpleNamespace(samples=SampleClips(lambda p: "/x"), ui=SimpleNamespace(broker=broker),
                           cfg=SimpleNamespace(recordings_path=lambda: rec.folder.parent))
    B._STATE[api] = {"core": core}
    try:
        sid = next(r["id"] for r in speaker_review(rec, store, None)["rows"])
        assert api.play_sample(rec.folder.name, sid).get("url") == "/x"  # looked up while the dialog is open
        broker.open_dialogs = lambda: []  # the dialog closed without a registration of its own
        assert "error" in api.play_sample(rec.folder.name, sid)
    finally:
        B._STATE.pop(api, None)

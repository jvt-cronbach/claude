"""0.5.2: ask only on contradiction, calibrated scores, the leak direction between the tracks, the aggregate
report and the bulk repair of the stale-calendar recordings."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from callrec.models import AsrResult, AsrSegment, Person, SpeakerTurn, Word
from callrec.review import Assignment, apply_assignments, set_participants
from callrec.speakers import calibrate, leakage, trackcheck
from callrec.speakers.calibrate import Calibrator
from callrec.speakers.identify import Params, Voice, build_candidates, identify
from callrec.speakers.profiles import PlainFilePersistence, ProfileStore
from tests.test_identify_041 import axis
from tests.test_pipeline import make_pipeline, recording_with_voices, short_cfg

DIM = 32


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    return ProfileStore(PlainFilePersistence(tmp_path / "vp.json"))


# -- synthetic voices with a "device" component (the channel effect) ---------------------------------------------
RNG = np.random.default_rng(7)
_Q = np.linalg.qr(RNG.normal(size=(DIM, 6)))[0]  # mutually unrelated people
PEOPLE = {k: _Q[:, i] for i, k in enumerate(("anna", "bernd", "clara", "dirk", "emil", "frida"))}
DEVICES = [RNG.normal(size=DIM) for _ in range(3)]
COMMON = RNG.normal(size=DIM)  # what all speech shares (real embeddings of different people are not orthogonal)


def voice(who: str, dev: int = 0, noise: float = 0.15, rng: np.random.Generator = RNG) -> np.ndarray:
    v = (PEOPLE[who] / np.linalg.norm(PEOPLE[who]) + 0.4 * DEVICES[dev] / np.linalg.norm(DEVICES[dev])
         + 0.6 * COMMON / np.linalg.norm(COMMON))
    v = v + noise * rng.normal(size=DIM) / np.sqrt(DIM) * 3
    return (v / np.linalg.norm(v)).astype(np.float32)


def mature_store(store: ProfileStore, people: tuple[str, ...] = ("anna", "bernd", "clara", "dirk", "emil"),
                 n: int = 10, rng: np.random.Generator = RNG) -> ProfileStore:
    for who in people:
        for i in range(n):
            store.learn(who.title(), f"{who}@firma.de", voice(who, i % 3, rng=rng), "m", recording=f"r-{who}-{i}",
                        speaker="S1", source="confirmed")
    return store


def decide(store: ProfileStore, voices: list[Voice], invited: list[str], policy: str = "contradiction",
           has_participants: bool = True):
    people = [Person(w.title(), f"{w}@firma.de") for w in invited]
    cands, others = build_candidates(people, people, store.all_profiles(), [])
    cal = Calibrator(store.all_profiles(), ignore_recording="now")
    return identify(voices, cands, others, Params(policy=policy), recording="now", cal=cal,
                    has_participants=has_participants)


# -- calibration ---------------------------------------------------------------------------------------------------
def test_tnorm_separates_people_and_profiles_mature(store: ProfileStore):
    mature_store(store)
    cal = Calibrator(store.all_profiles())
    anna = store.find("Anna", "anna@firma.de", "m")
    assert anna is not None and cal.mature(anna.id)
    m = cal.maturity(anna.id)
    assert m.confirmed == 10 and "ausgereift" in m.text()
    rng = np.random.default_rng(1)
    same = [cal.score(anna.id, voice("anna", d, rng=rng)) for d in range(3) for _ in range(5)]
    other = [cal.score(anna.id, voice(w, d, rng=rng)) for w in ("bernd", "clara", "dirk") for d in range(3)]
    assert min(same) > max(other)  # type: ignore[type-var]
    assert np.median(same) >= calibrate.ACCEPT and np.median(other) < 0  # type: ignore[arg-type]


def test_calibration_needs_a_cohort(store: ProfileStore):
    store.learn("Anna", "anna@firma.de", voice("anna"), "m", recording="r1", speaker="S1", source="manual")
    cal = Calibrator(store.all_profiles())
    pid = store.all_profiles()[0].id
    assert not cal.usable(pid) and cal.score(pid, voice("anna")) is None and not cal.mature(pid)


def test_consistent_sole_samples_mature_a_profile_without_clicks(store: ProfileStore):
    mature_store(store, ("bernd", "clara", "dirk"), n=4)
    for i in range(10):  # named by the invitation in 10 calls, never confirmed - mutually consistent voices
        store.learn("Anna", "anna@firma.de", voice("anna", i % 3), "m", recording=f"a{i}", speaker="S1", source="sole")
    cal = Calibrator(store.all_profiles())
    anna = store.find("Anna", "anna@firma.de", "m")
    assert anna is not None
    m = cal.maturity(anna.id)
    assert m.corroborated >= 9 and m.mature
    # a single stray sample of somebody else among them is not corroborated
    store.learn("Anna", "anna@firma.de", voice("dirk"), "m", recording="x", speaker="S1", source="sole")
    anna = store.find("Anna", "anna@firma.de", "m")
    assert anna is not None
    idx = calibrate.corroborated_auto(anna, list(Calibrator(store.all_profiles()).cohort(anna.id)))
    assert len(anna.contributions) - 1 not in idx


# -- the new default: ask only on contradiction ---------------------------------------------------------------------
def test_two_person_call_without_profile_is_named_without_asking(store: ProfileStore):
    mature_store(store)
    o = decide(store, [Voice("S1", voice("frida"), 40.0)], ["frida"])["S1"]
    assert o.name == "Frida" and o.rule == "single" and not o.confirm and o.learn == "sole"
    assert "ohne Stimmvergleich" in o.why
    # the old gate ("Nachfragen bei Unsicherheit") asks here
    assert decide(store, [Voice("S1", voice("frida"), 40.0)], ["frida"], policy="uncertain")["S1"].confirm


def test_two_person_call_with_a_mature_matching_profile_never_asks(store: ProfileStore):
    mature_store(store)
    for dev in range(3):
        o = decide(store, [Voice("S1", voice("anna", dev, rng=np.random.default_rng(dev)), 40.0)], ["anna"])["S1"]
        assert o.name == "Anna" and not o.confirm and o.explain.get("mature") is True


def test_two_person_call_colleague_clearly_closer_is_a_question(store: ProfileStore):
    mature_store(store)
    o = decide(store, [Voice("S1", voice("bernd"), 40.0)], ["anna"])["S1"]
    assert o.name == "" and o.preselect == "Anna" and o.suggestion is not None and o.suggestion[0] == "Bernd"
    assert o.explain["decision"] in ("guard", "mismatch")


def test_two_person_call_unknown_stranger_instead_of_mature_invitee_is_a_question(store: ProfileStore):
    mature_store(store, ("anna", "bernd", "clara", "dirk"))
    anna_dir = PEOPLE["anna"] / np.linalg.norm(PEOPLE["anna"])
    stranger = voice("frida") - 0.5 * anna_dir  # nothing like Anna
    o = decide(store, [Voice("S1", (stranger / np.linalg.norm(stranger)).astype(np.float32), 40.0)], ["anna"])["S1"]
    assert o.name == "" and o.explain["decision"] == "mismatch" and o.preselect == "Anna"
    assert "kam jemand anderes" in o.why


def test_two_person_call_immature_profile_weak_match_is_named_but_not_learned(store: ProfileStore):
    mature_store(store, ("bernd", "clara", "dirk"), n=4)
    store.learn("Anna", "anna@firma.de", voice("anna", 0), "m", recording="a0", speaker="S1", source="manual")
    o = decide(store, [Voice("S1", voice("emil"), 40.0)], ["anna"])["S1"]  # a stranger, Anna not mature
    # either a question (a known voice clearly closer) or the name of the invitation (the accepted risk) - but
    # never a lesson for Anna's profile
    assert o.learn == "" and (o.name == "" or (o.name == "Anna" and not o.confirm))


def test_elimination_without_profile_is_named_without_asking(store: ProfileStore):
    mature_store(store)
    out = decide(store, [Voice("S1", voice("anna"), 40.0), Voice("S2", voice("frida"), 40.0)], ["anna", "frida"])
    assert out["S1"].name == "Anna" and out["S2"].name == "Frida" and out["S2"].rule == "elimination"
    assert not out["S1"].confirm and not out["S2"].confirm


def test_adhoc_call_with_one_mature_voice_is_preselected_not_named(store: ProfileStore):
    """Names only for participants of the call: without a participant list a clearly matching mature profile is
    offered pre-selected in the dialog (one click), the voice stays "Sprecher n" and nothing is learned."""
    mature_store(store)
    o = decide(store, [Voice("S1", voice("bernd", 1), 40.0)], [], has_participants=False)["S1"]
    assert o.name == "" and o.rule == "" and not o.confirm and o.learn == ""
    bernd = store.find("Bernd", "bernd@firma.de", "m")
    assert bernd is not None
    assert o.preselect == "Bernd" and o.preselect_profile_id == bernd.id and o.preselect_score is not None
    assert o.explain["decision"] == "open" and o.explain["known_voice"] == "Bernd"
    assert "vorausgewählt: Bernd" in o.why and "einmal bestätigen" in o.why
    # a stranger: neither a name nor this pre-selection
    stranger = decide(store, [Voice("S1", voice("frida"), 40.0)], [], has_participants=False)["S1"]
    assert stranger.name == "" and "known_voice" not in stranger.explain
    # policy "Nie": the same open voice (the chain never opens the dialog), still no name
    never = decide(store, [Voice("S1", voice("bernd", 1), 40.0)], [], policy="never", has_participants=False)["S1"]
    assert never.name == "" and never.learn == "" and not never.confirm
    # the old policy does not name ad-hoc voices either
    assert decide(store, [Voice("S1", voice("bernd", 1), 40.0)], [], policy="uncertain",
                  has_participants=False)["S1"].name == ""


def test_policy_never_never_flags(store: ProfileStore):
    o = decide(store, [Voice("S1", axis(3), 40.0)], ["karl"], policy="never")["S1"]
    assert o.name == "Karl" and not o.confirm


# -- learning stays safe ----------------------------------------------------------------------------------------------
def test_correction_removes_everything_the_call_taught_the_wrong_profile(store: ProfileStore, tmp_path: Path):
    pipeline, _, _ = make_pipeline(store)
    rec = recording_with_voices(tmp_path / "k", 760, 770)
    set_participants(rec, [Person("Kunde, Karl", "karl@kunde.de")])
    pipeline.run(rec)
    karl = store.find("Kunde, Karl", "karl@kunde.de", "fake-embedder")
    assert karl is not None and [c.source for c in karl.contributions] == ["sole"]
    assert karl.contributions[0].weight == 0.5  # unconfirmed samples weigh less (0.5.2)
    msgs = apply_assignments(rec, [Assignment("S1", "Fremd, Fritz", save_profile=False)], store, lambda: None)
    assert store.find("Kunde, Karl", "karl@kunde.de", "fake-embedder") is None  # it only held this call
    assert any("zurückgenommen" in m for m in msgs)


# -- the transcript says which names are automatic -----------------------------------------------------------------
def test_transcript_header_marks_automatic_names_with_rule_and_evidence(store: ProfileStore, tmp_path: Path):
    pipeline, _, _ = make_pipeline(store)
    rec = recording_with_voices(tmp_path / "k", 760, 770)
    set_participants(rec, [Person("Kunde, Karl", "karl@kunde.de")])
    pipeline.run(rec)
    md = rec.transcript_path.read_text(encoding="utf-8")
    assert "**Automatisch benannt:** Kunde, Karl (einzige weitere Person des Termins, ohne Stimmvergleich)" in md
    assert rec.load_meta()["processing"]["identification"]["policy"] == "contradiction"


# -- the summary (and through it the hand-over) says which names nobody checked ----------------------------------------
def test_summary_and_handoff_mark_unreviewed_automatic_names_until_confirmed(store: ProfileStore, tmp_path: Path):
    from callrec.handoff import build_summary_document

    pipeline, _, summ = make_pipeline(store)
    rec = recording_with_voices(tmp_path / "k", 760, 770)
    set_participants(rec, [Person("Kunde, Karl", "karl@kunde.de")])
    pipeline.run(rec)
    line = "**Sprecher:** automatisch zugeordnet, nicht geprüft: Kunde, Karl"
    summary = rec.summary_path.read_text(encoding="utf-8")
    head, _sep, body = summary.partition("## Kurzfassung")
    assert line in head and line not in body  # in the head, outside the generated sections
    assert not any("nicht geprüft" in x for lines in summ.seen for x in lines)  # never sent to the model
    assert rec.load_meta()["processing"]["summary"]["unreviewed_auto"] == ["Kunde, Karl"]
    doc = build_summary_document(rec).markdown
    _front_matter, header, rest = doc.split("\n---\n", 2)
    assert f"- {line}" in header and "nicht geprüft" not in rest and "## Kurzfassung" in rest
    # confirmed in "Sprecher zuordnen", summary regenerated: no line any more, in neither document
    apply_assignments(rec, [Assignment("S1", "Kunde, Karl", save_profile=True)], store, lambda: None)
    assert rec.load_speakers()["S1"].source == "manual"
    pipeline.run(rec, {"summarize"})
    assert "nicht geprüft" not in rec.summary_path.read_text(encoding="utf-8")
    assert "nicht geprüft" not in build_summary_document(rec).markdown
    assert rec.load_meta()["processing"]["summary"]["unreviewed_auto"] == []


def test_summary_without_automatic_names_has_no_unreviewed_line():
    from callrec.models import SpeakerInfo
    from callrec.summary import render_summary_md
    from callrec.transcript import unreviewed_auto_names

    sp = {"S1": SpeakerInfo("S1", "Sprecher 1", name="Anna", source="manual"),
          "S2": SpeakerInfo("S2", "Sprecher 2"),
          "S3": SpeakerInfo("S3", "Sprecher 3", name="Bernd", source="auto"),
          "S4": SpeakerInfo("S4", "Sprecher 4", name="Bernd", source="auto"),
          "S5": SpeakerInfo("S5", "Sprecher 5", name="Clara", source="auto")}  # no text: not in the transcript
    assert unreviewed_auto_names(sp, {"S1", "S2"}) == []
    assert unreviewed_auto_names(sp, {"S1", "S3", "S4"}) == ["Bernd"]
    assert "nicht geprüft" not in render_summary_md("T", "## Kurzfassung\nX", "m", "heute")
    md = render_summary_md("T", "## Kurzfassung\nX", "m", "heute", unreviewed=["Bernd", "Clara"])
    assert "**Sprecher:** automatisch zugeordnet, nicht geprüft: Bernd, Clara" in md


# -- the guided processing ----------------------------------------------------------------------------------------------
def test_chain_never_policy_skips_the_dialog_and_does_not_wait(tmp_path: Path):
    from callrec.postcall import STAGE_REVIEW, ProcessingChain
    from tests.conftest import make_recording

    rec = make_recording(tmp_path / "recs", with_parts=False)
    rec.update_meta(["processing", "speakers"], {"unassigned": 1, "unconfirmed": 1})
    seen: list[str] = []
    submitted: list[frozenset[str]] = []
    chain = ProcessingChain(submit=lambda r, steps, done: submitted.append(steps), post=lambda fn: fn(),
                            review=lambda r: seen.append("dialog") or True, handoff=lambda r, n: {},
                            handoff_ready=lambda: (True, ""), notify=lambda t, x: None,
                            unassigned=lambda r: 1, ask_policy=lambda: "never")
    rec.update_meta(["processing", "chain"], {"plan": {"transcript": True, "speakers": True, "summary": True,
                                                       "handoff": False}, "stage": STAGE_REVIEW, "log": []})
    chain._run_stage(rec, STAGE_REVIEW)
    assert seen == [] and submitted == [frozenset({"summarize"})]  # straight on to the summary, no waiting
    chain2 = ProcessingChain(submit=lambda r, steps, done: submitted.append(steps), post=lambda fn: fn(),
                             review=lambda r: seen.append("dialog") or True, handoff=lambda r, n: {},
                             handoff_ready=lambda: (True, ""), notify=lambda t, x: None, unassigned=lambda r: 1)
    chain2._run_stage(rec, STAGE_REVIEW)
    assert seen == ["dialog"]


# -- configuration ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value,policy", [(0.75, "contradiction"), (0.6, "uncertain"), (0.0, "never"), (None, "contradiction")])
def test_ask_policy_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: float | None, policy: str):
    from callrec import config as C

    monkeypatch.setattr(C, "_remember_notice", lambda cfg, text: cfg.warnings.append(text))
    p = tmp_path / "config.toml"
    line = f"confirm_below = {value}\n" if value is not None else ""
    p.write_text("[speakers]\nsingle_participant_rule = true\n" + line, encoding="utf-8")
    cfg = C.load_config(p, preset="")
    assert cfg.speakers.ask_policy == policy
    assert f'ask_policy = "{policy}"' in p.read_text(encoding="utf-8")
    assert any("0.5.2" in w for w in cfg.warnings)
    again = C.load_config(p, preset="")  # once only
    assert again.speakers.ask_policy == policy and not any("0.5.2" in w for w in again.warnings)


def test_ask_policy_is_not_settable_by_a_preset():
    from callrec.config import Config, apply_preset

    out = apply_preset(Config(), {"speakers": {"ask_policy": "never", "confirm_below": 0.0}}, "p")
    assert out.speakers.ask_policy == "contradiction" and out.speakers.confirm_below == 0.75
    assert any("ask_policy" in w for w in out.warnings)


def test_settings_offer_the_policy_in_plain_words():
    from callrec.ui.settingsmodel import PAGES

    f = next(f for p in PAGES for f in p.fields if f.id == "speakers.ask_policy")
    assert [c[1] for c in f.choices] == ["Nachfragen nur bei Widerspruch (Standard)", "Nachfragen bei Unsicherheit",
                                         "Nie nachfragen"]
    assert "{" not in f.help and "von 100 Gesprächen" in f.help


# -- leak direction (the false "eigene Stimme") ------------------------------------------------------------------------
def _speech(n: int, rng: np.random.Generator) -> np.ndarray:
    on = np.repeat(rng.random(n // 10 + 1) > 0.35, 10)[:n]
    return (on * rng.uniform(0.05, 0.2, size=n) + 1e-4).astype(np.float32)


def envelopes(kind: str, seconds: float = 40.0) -> tuple[np.ndarray, np.ndarray, list[SpeakerTurn]]:
    """Remote speaker S1 talks 0-15 s, you talk 20-35 s. ``kind``: echo (S1 audible on the mic, -20 dB, 60 ms
    later), sidetone (your voice on the remote track, -8 dB, 40 ms later, as cluster S2), clean."""
    rng = np.random.default_rng(3)
    n = int(seconds / 0.02)
    rem, mic = np.full(n, 1e-4, np.float32), np.full(n, 1e-4, np.float32)
    a, b = int(0 / 0.02), int(15 / 0.02)
    c, d = int(20 / 0.02), int(35 / 0.02)
    rem[a:b] = _speech(b - a, rng)
    mic[c:d] = _speech(d - c, rng)
    turns = [SpeakerTurn(0.0, 15.0, "S1")]
    if kind == "echo":
        mic[a + 3:b + 3] += rem[a:b] * 0.1
    if kind == "sidetone":
        rem[c + 2:d + 2] += mic[c:d] * 0.4
        turns.append(SpeakerTurn(20.0, 35.0, "S2"))
    return mic, rem, turns


def test_leak_direction_echo_sidetone_and_none():
    mic, rem, turns = envelopes("echo")
    rep = leakage.analyse(mic, rem, turns)
    assert rep.kind("S1") == "echo" and rep.echo_into_mic and rep.speakers["S1"].mic_rel_db < -9
    mic, rem, turns = envelopes("sidetone")
    rep = leakage.analyse(mic, rem, turns)
    assert rep.kind("S2") == "self" and rep.kind("S1") in ("none", "unclear") and not rep.echo_into_mic
    mic, rem, turns = envelopes("clean")
    assert leakage.analyse(mic, rem, turns).kind("S1") == "none"
    spans = leakage.mic_only_spans([(0.0, 40.0)], rem)
    assert spans and all(s >= 15.0 for s, _e in spans)  # your voice only where the remote track is silent


def _asr(words: list[tuple[float, str]]) -> AsrResult:
    return AsrResult("de", 40, [AsrSegment(t, t + 0.8, w, [Word(t, t + 0.8, " " + w)]) for t, w in words])


def test_remote_voice_leaking_into_the_mic_is_never_taken_for_you():
    mic, rem, turns = envelopes("echo")
    remote_words = [(1.0 + i * 1.2, f"wort{i}") for i in range(12)]
    mic_words = [(t + 0.06, w) for t, w in remote_words[:7]] + [(21.0 + i, f"mein{i}") for i in range(10)]
    embs = {"S1": axis(1)}
    # 0.5.1: same words at the same times (58 %) + the "own voice" embedding contaminated by the echo -> "you"
    old = trackcheck.check(_asr(mic_words), _asr(remote_words), turns, embs, axis(1))
    assert "S1" in old.self_suspects  # the false positive of the user's report (as a mere hint now)
    new = trackcheck.check(_asr(mic_words), _asr(remote_words), turns, embs, axis(1),
                           leak=leakage.analyse(mic, rem, turns))
    assert new.self_suspects == {} and new.mic_echo and any("Mikrofon zu hören" in w for w in new.warnings)
    lk = leakage.analyse(mic, rem, turns)
    drop = leakage.leaked_mic_words(_asr(mic_words), _asr(remote_words), turns, leakage.echo_source(new.to_dict()),
                                    mic_db=leakage.to_db(mic), own_level_db=lk.own_level_db)
    assert len(drop) == 7  # exactly the leaked copies; your own words stay
    kept = leakage.without_words(_asr(mic_words), drop)
    assert [s.text for s in kept.segments] == [f"mein{i}" for i in range(10)]


def test_sidetone_is_measured_and_never_removed_from_the_mic():
    mic, rem, turns = envelopes("sidetone")
    mine = [(21.0 + i, f"mein{i}") for i in range(12)]
    remote = [(1.0 + i, f"wort{i}") for i in range(10)] + [(t + 0.05, w) for t, w in mine]
    rep = trackcheck.check(_asr(mine), _asr(remote), turns, {}, None, leak=leakage.analyse(mic, rem, turns))
    assert rep.measured_self("S2") and not rep.measured_self("S1") and "S1" not in rep.self_suspects
    lk = leakage.analyse(mic, rem, turns)
    assert leakage.echo_source(rep.to_dict()) is None or not leakage.leaked_mic_words(
        _asr(mine), _asr(remote), turns, leakage.echo_source(rep.to_dict()), mic_db=leakage.to_db(mic),
        own_level_db=lk.own_level_db)


def test_echo_recording_is_named_and_the_duplicates_are_removed(store: ProfileStore, tmp_path: Path):
    """End to end: the remote voice leaks into the mic; 0.5.1 hid it as "eigene Stimme" - now it is named after
    the only other participant, and its words appear once, under its name."""
    pipeline, _, _ = make_pipeline(store)
    rec = recording_with_voices(tmp_path / "e", 760, 770)
    set_participants(rec, [Person("Ich Selbst", "ich@firma.de"), Person("Kunde, Karl", "karl@kunde.de")])
    pipeline.run(rec)
    # what the echo does to the recording: the mic transcript holds Karl's words a little later, the "own voice"
    # embedding is Karl's, and the envelopes show Karl's voice attenuated and delayed on the microphone
    remote = rec.load_asr("remote")
    assert remote is not None
    leaked = [AsrSegment(s.start + 0.06, s.end + 0.06, s.text, [Word(w.start + 0.06, w.end + 0.06, w.text)
                                                                for w in s.words]) for s in remote.segments]
    mic = rec.load_asr("mic")
    assert mic is not None
    rec.save_asr("mic", AsrResult(mic.language, mic.duration, sorted(mic.segments + leaked, key=lambda s: s.start)))
    embs, model = rec.load_embeddings()
    rec.save_embeddings(embs, model, next(iter(embs.values())))
    m, r, _t = envelopes("echo", 40.0)
    r2, m2 = np.full_like(r, 1e-4), np.full_like(m, 1e-4)
    r2[50:300] = r[50:300]  # Karl 1-6 s
    m2[53:303] = r[50:300] * 0.1
    m2[500:1500] = m[1000:2000]  # you, 10-30 s
    rec.save_envelopes(m2, r2)
    pipeline.run(rec, {"identify", "render"})
    s1 = rec.load_speakers()["S1"]
    assert s1.name == "Kunde, Karl" and not s1.self_suspect
    md = rec.transcript_path.read_text(encoding="utf-8")
    body = md.split("---", 1)[1]
    assert body.count("erste Stimme") == 1 and body.count("zweite Stimme") == 1
    assert "Gegenseite war auf dem Mikrofon zu hören" in md


def test_reidentify_backfills_envelopes_from_the_audio(store: ProfileStore, tmp_path: Path):
    pipeline, _, _ = make_pipeline(store)
    rec = recording_with_voices(tmp_path / "b", 760, 770)
    pipeline.run(rec)
    rec.envelopes_path.unlink()  # a recording of 0.5.1
    pipeline.run(rec, {"identify", "render"})
    assert rec.load_envelopes() is not None
    assert (rec.load_trackcheck().get("signal") or {}).get("self_embedding") == "mic_only"


# -- the aggregate report --------------------------------------------------------------------------------------------
def test_report_counts_reasons_replays_and_anonymises(store: ProfileStore, tmp_path: Path):
    from callrec.speakers import report

    root = tmp_path / "recs"
    cfg = short_cfg()
    pipeline, _, _ = make_pipeline(store, cfg=cfg)
    r1 = recording_with_voices(root, 760, 770)
    set_participants(r1, [Person("Kunde, Karl", "karl@kunde.de")])
    pipeline.run(r1)
    data = report.build(root, store, cfg, last=10, include_names=False, pipeline=pipeline)
    assert data["recordings_analysed"] == 1 and data["totals"]["two_person"]["recordings"] == 1
    assert data["replay"]["recordings"] == 1 and data["replay"]["two_person_new_questions"] == 0
    text = json.dumps(data, ensure_ascii=False)
    assert "Karl" not in text and "karl@" not in text and re.search(r"Person \d", text)
    assert "embedding" not in text and "Hallo" not in text  # no embeddings, no transcript text
    lines = report.text_lines(data)
    assert any("zu zweit" in line for line in lines)
    named = report.build(root, store, cfg, last=10, include_names=True)
    assert "Kunde, Karl" in json.dumps(named, ensure_ascii=False)


def test_report_reason_buckets():
    from callrec.speakers.report import reason_bucket

    assert reason_bucket({"decision": "open", "reason": "keine Teilnehmerliste für diese Aufnahme"}) == "no_participants"
    assert reason_bucket({"decision": "blocked", "reason": "vermutlich die eigene Stimme"}) == "own_voice"
    assert reason_bucket({"decision": "named", "confirm": True, "score": None}) == "flag_no_voice_evidence"
    assert reason_bucket({"decision": "named", "confirm": False, "score": 0.9}) == ""
    assert reason_bucket({"decision": "guard"}) == "uninvited_close"


def test_cli_speakers_report_runs(store: ProfileStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]):
    from callrec import cli

    cfg = short_cfg()
    cfg.general.recordings_dir = str(tmp_path / "recs")
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: cfg)
    import callrec.factory as factory

    monkeypatch.setattr(factory, "profile_store", lambda: store)
    out = tmp_path / "r.json"
    assert cli.main(["speakers", "report", "--last", "5", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["format"] == "callrec-speaker-report-1"
    assert "Anonymisierte Auswertung gespeichert" in capsys.readouterr().out


# -- the stale-calendar recordings ----------------------------------------------------------------------------------
def test_rebind_finds_the_real_event_previews_backs_up_and_reidentifies(store: ProfileStore, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch):
    from callrec import paths
    from callrec.models import CalendarEvent
    from callrec.speakers import backup, rebind

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path / "data")
    pipeline, _, _ = make_pipeline(store)
    rec = recording_with_voices(tmp_path / "s", 760, 770)
    start = rec.started_at()
    assert start is not None
    monday = start - timedelta(days=2)
    stale = CalendarEvent("ev-mon", "Montagsrunde", monday, monday + timedelta(hours=1),
                          attendees=[Person("Alt, Anna", "anna@firma.de"), Person("Alt, Bernd", "bernd@firma.de")])
    rec.update_meta(["event"], stale.to_dict())
    set_participants(rec, [*stale.participants(), Person("Von Hand", "", "assigned")])
    pipeline.run(rec)
    right = CalendarEvent("ev-now", "Kunde Karl", start - timedelta(minutes=5), start + timedelta(minutes=30),
                          attendees=[Person("Kunde, Karl", "karl@kunde.de")])
    cal = SimpleNamespace(events_for_recording=lambda s, e: [right])
    rp = rebind.plan([rec], cal, start.date() - timedelta(days=1), start.date())
    assert len(rp.changes) == 1 and "Montagsrunde" in rp.lines()[1] and rec.load_meta()["event"]["id"] == "ev-mon"
    done = rebind.apply(store, rp, lambda r: pipeline.run(r, {"identify", "render"}))
    meta = rec.load_meta()
    assert meta["event"]["id"] == "ev-now" and meta["event_stale"]["event"]["id"] == "ev-mon"
    assert [p["name"] for p in meta["participants"]] == ["Kunde, Karl", "Von Hand"]
    ident = meta["processing"]["identification"]  # recognised again with the right participants
    assert ident["participants"] == 2 and "Kunde, Karl" in json.dumps(ident["decisions"], ensure_ascii=False)
    assert backup.latest() is not None and any("Sicherung" in d for d in done)
    assert rebind.plan([rec], cal, start.date(), start.date()).changes == []  # repaired: nothing left


def test_stale_event_detection():
    from callrec.speakers.report import stale_event

    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    ok = {"event": {"start": now.isoformat(), "end": (now + timedelta(hours=1)).isoformat()},
          "recording": {"started_at": (now + timedelta(minutes=2)).isoformat(), "duration_s": 600}}
    old = {"event": {"start": (now - timedelta(days=2)).isoformat(), "end": (now - timedelta(days=2, hours=-1)).isoformat()},
           "recording": {"started_at": now.isoformat(), "duration_s": 600}}
    assert not stale_event(ok) and stale_event(old) and not stale_event({"recording": {}})


# -- "Anhören" in "Sprecher zuordnen" (0.5.1: "Für diese Stimme gibt es keine Hörprobe." on every click) --------


def _processed_recording(tmp_path: Path, profiles: ProfileStore):  # type: ignore[no-untyped-def]
    from callrec.pipeline import ALL_STEPS

    rec = recording_with_voices(tmp_path / "r1", 330, 550)
    pipeline, _tr, _summ = make_pipeline(profiles)
    pipeline.run(rec, ALL_STEPS - {"summarize"})
    return rec


def test_two_open_review_dialogs_keep_their_samples(store: ProfileStore, tmp_path: Path):
    """Closing one review dialog (e.g. opened from the list while the dialog of the processing chain for the
    same recording was still open) wiped the samples of the other one in 0.5.1."""
    from callrec.ui import dto
    from callrec.ui.webdialogs import SampleClips

    rec = _processed_recording(tmp_path, store)
    published: list[Path] = []
    clips = SampleClips(lambda p: (published.append(p), f"/clip/{p.name}")[1])
    first = dto.speaker_review(rec, store, None, in_chain=True)
    second = dto.speaker_review(rec, store, None)
    sid = next(r["id"] for r in first["rows"] if r["can_play"])
    t1 = clips.register(rec, first)
    t2 = clips.register(rec, second)
    clips.release(t2)  # the dialog opened later is closed first
    out = clips.url(rec.folder.name, sid)
    assert out["url"].startswith("/clip/") and out["count"] >= 1
    assert clips.url(rec.folder.name, "ME")["url"]  # your own row too
    clips.release(t1)
    assert not any(p.exists() for p in published)  # the files go once no dialog is open


def test_unregistered_voice_is_looked_up_from_the_recording(store: ProfileStore, tmp_path: Path):
    from callrec.ui import dto
    from callrec.ui.webdialogs import NoSample, SampleClips

    rec = _processed_recording(tmp_path, store)
    data = dto.speaker_review(rec, store, None)
    sid = next(r["id"] for r in data["rows"] if r["can_play"])
    clips = SampleClips(lambda p: str(p))
    with pytest.raises(NoSample):  # not registered and no recording given (no dialog open for it)
        clips.url(rec.folder.name, sid)
    assert clips.url(rec.folder.name, sid, rec=rec)["count"] >= 1
    with pytest.raises(NoSample):
        clips.url(rec.folder.name, "S99", rec=rec)


def test_every_offered_voice_can_play_or_says_why(store: ProfileStore, tmp_path: Path):
    from callrec.review import speaker_overview
    from callrec.ui import dto

    rec = _processed_recording(tmp_path, store)
    data = dto.speaker_review(rec, store, None)
    for row in [data["me"], *data["rows"]]:
        assert row["can_play"] or row["play_reason"]
        assert bool(row["play_reason"]) is not row["can_play"]
    # every listed voice has at least one passage (overlapped-only voices fall back to their longest turn)
    ov = speaker_overview(rec)
    assert all(o.samples for o in ov)
    (rec.folder / "audio").rename(rec.folder / "audio_gone")
    gone = dto.speaker_review(rec, store, None)
    assert all(not r["can_play"] and "Audiodateien" in r["play_reason"] for r in gone["rows"])


def test_bridge_play_sample_without_passage_is_a_message_not_an_error(store: ProfileStore, tmp_path: Path,
                                                                    caplog: pytest.LogCaptureFixture):
    import logging

    from callrec.ui import bridge as B
    from callrec.ui.webdialogs import SampleClips

    rec = _processed_recording(tmp_path, store)
    api = object.__new__(B.Bridge)
    broker = SimpleNamespace(open_dialogs=lambda: [{"kind": "review", "data": {"id": rec.folder.name}}])
    core = SimpleNamespace(samples=SampleClips(lambda p: "/x"), ui=SimpleNamespace(broker=broker),
                           cfg=SimpleNamespace(recordings_path=lambda: rec.folder.parent))
    B._STATE[api] = {"core": core}
    try:
        with caplog.at_level(logging.INFO):
            res = api.play_sample(rec.folder.name, "S99")
        assert res == {"error": "Für diese Stimme gibt es keine Hörprobe."}
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        from callrec.ui.dto import speaker_review

        sid = next(r["id"] for r in speaker_review(rec, store, None)["rows"])
        assert api.play_sample(rec.folder.name, sid).get("url") == "/x"  # looked up: the dialog is open
        broker.open_dialogs = lambda: []
        assert "error" in api.play_sample(rec.folder.name, "S98")
    finally:
        B._STATE.pop(api, None)


def _headset(rel: float = 0.1) -> tuple[np.ndarray, np.ndarray, list[SpeakerTurn]]:
    """Open-ear headset (Shokz): S1 talks 0-15 s and is audible on the mic (``rel`` of its level, 60 ms later);
    you talk 20-66 s on your own."""
    rng = np.random.default_rng(5)
    n = int(70 / 0.02)
    rem, mic = np.full(n, 1e-4, np.float32), np.full(n, 1e-4, np.float32)
    rem[0:750] = _speech(750, rng)
    mic[1000:3300] = _speech(2300, rng)
    mic[3:753] += rem[0:750] * rel
    return mic, rem, [SpeakerTurn(0.0, 15.0, "S1")]


def test_open_headset_leak_is_a_calm_hint_not_an_alarm():
    mic, rem, turns = _headset()
    remote_words = [(1.0 + i * 1.2, f"wort{i}") for i in range(12)]
    mic_words = [(t + 0.06, w) for t, w in remote_words[:8]] + [(21.0 + i, f"mein{i}") for i in range(25)]
    leak = leakage.analyse(mic, rem, turns)
    assert leak.echo_into_mic and leak.own_s >= trackcheck.HEADSET_LEAK_MIN_OWN_S
    rep = trackcheck.check(_asr(mic_words), _asr(remote_words), turns, {"S1": axis(1)}, axis(2), leak=leak)
    assert rep.info == [trackcheck.HEADSET_LEAK_INFO] and rep.warnings == []  # no "Mikrofon prüfen" banner
    assert rep.mic_echo and not rep.mic_unreliable and rep.self_suspects == {}
    drop = leakage.leaked_mic_words(_asr(mic_words), _asr(remote_words), turns, leakage.echo_source(rep.to_dict()),
                                    mic_db=leakage.to_db(mic), own_level_db=leak.own_level_db)
    assert len(drop) == 8  # the copies go, your own words stay
    # a loud copy (speaker, -6 dB) is a real problem and still warns
    mic, rem, turns = _headset(0.5)
    loud = trackcheck.check(_asr(mic_words), _asr(remote_words), turns, {"S1": axis(1)}, axis(2),
                            leak=leakage.analyse(mic, rem, turns))
    assert loud.warnings and not loud.info


def test_headset_hint_is_shown_only_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from callrec import notices, paths
    from callrec import pipeline as P

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    shown: list[str] = []
    monkeypatch.setattr(notices, "add", lambda *a, **k: shown.append(str(a[0] if a else k)))
    assert P._notice_once(trackcheck.HEADSET_LEAK_INFO) is not False
    P._notice_once(trackcheck.HEADSET_LEAK_INFO)
    P._notice_once(trackcheck.HEADSET_LEAK_INFO)
    assert len(shown) == 1


def test_near_twin_voices_are_never_named_silently(store: ProfileStore):
    """Two invitees, one with a mature profile, and both remote voices sound like that profile: neither the
    profile rule nor the elimination (its swap check) may name them without asking."""
    mature_store(store)
    rng = np.random.default_rng(9)
    out = decide(store, [Voice("S1", voice("anna", 0, rng=rng), 60.0), Voice("S2", voice("anna", 1, rng=rng), 60.0)],
                 ["anna", "frida"])
    assert all(not o.name or o.confirm for o in out.values()), out
    assert any("ebenso" in o.why or o.explain.get("swap_with") for o in out.values())


W_SWAP = 0.45


def test_elimination_after_an_immature_profile_asks_when_the_leftover_fits_it_too(store: ProfileStore):
    """Anna's profile has a single sample: S1 gets her name, the leftover S2 (named Frida by elimination) fits that
    profile a little less - more than the joint-assignment margin apart, but an immature profile proves little
    across devices: "vertauscht?" is asked (simulation: a Dirk/Frida swap reached the summary unreviewed)."""
    mature_store(store, ("bernd", "clara", "dirk", "emil"), rng=np.random.default_rng(0))
    rng = np.random.default_rng(3)
    store.learn("Anna", "anna@firma.de", voice("anna", 0, rng=rng), "m", recording="a0", speaker="S1", source="manual")
    s2 = W_SWAP * voice("anna", 0, rng=rng) + (1 - W_SWAP) * voice("frida", 0, rng=rng)
    s1 = voice("anna", 1, rng=rng)
    out = decide(store, [Voice("S1", s1, 60.0), Voice("S2", (s2 / np.linalg.norm(s2)).astype(np.float32), 60.0)],
                 ["anna", "frida"])
    assert out["S1"].name == "Anna" and not out["S1"].confirm
    assert out["S2"].name == "Frida" and out["S2"].rule == "elimination" and out["S2"].confirm
    assert out["S2"].explain.get("swap_with") == "Anna" and "vertauscht" in out["S2"].why

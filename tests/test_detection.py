"""Comparaison de deux découpages sur des WAV mono à frontières connues."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from concertcutter import edits, project
from concertcutter.detect_hmm import CLASSIC_METHOD, PREVIEW_METHOD, HmmParams, analyze
from concertcutter.segment import Analysis
from concertcutter.spectral import extract
from concertcutter.web.jobs import Job
from concertcutter.web.session import Session, SessionError


class DetectionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": root.name}))
        self.wav = Path(root.name) / "concert.wav"
        self.rate = 8000
        self.music = 0.14 * np.sin(2 * np.pi * 440 * np.arange(20 * self.rate) / self.rate)
        self.applause = np.random.default_rng(42).normal(0, 0.1, 10 * self.rate)

    def write(self, middle):
        sf.write(self.wav, np.concatenate([self.music, middle, self.music]), self.rate)

    def test_quiet_sustained_notes_and_digital_silence(self):
        self.write(self.music[:10 * self.rate] / 8)
        classic = analyze(self.wav)
        self.assertEqual(classic.params["method"], CLASSIC_METHOD)
        self.assertEqual(len(classic.tracks), 2)
        preview = analyze(self.wav, preview=True)
        self.assertEqual([(t.start, t.end) for t in preview.tracks], [(0, 50)])
        self.write(np.zeros(10 * self.rate))
        preview = analyze(self.wav, preview=True)
        self.assertEqual([(t.start, t.end) for t in preview.tracks], [(0, 20), (30, 50)])

    def test_loud_applause_even_without_chroma_and_shared_constraints(self):
        self.write(self.applause)
        features = extract(self.wav)
        features.chroma = np.zeros((len(features), 0))
        preview = analyze(self.wav, features=features, preview=True)
        self.assertEqual([(t.start, t.end) for t in preview.tracks], [(0, 20), (30, 50)])
        for params in (HmmParams(min_gap_s=11), HmmParams(expected_tracks=1)):
            found = analyze(self.wav, params, features, preview=True)
            self.assertEqual([(t.start, t.end) for t in found.tracks], [(0, 50)])

    def test_preview_failure_keeps_classic_available(self):
        self.write(self.music)
        session = Session()
        session.open(self.wav)

        def detect(*args, **kwargs):
            if kwargs.get("preview"):
                raise ValueError("preview")
            return analyze(*args, **kwargs)

        with patch("concertcutter.web.session.analyze", side_effect=detect), self.assertLogs():
            state = session.analyze(Job("1", "analyze"))
        self.assertNotIn("comparison", state)
        self.assertEqual(session.analysis.params["method"], CLASSIC_METHOD)
        session.save()

    def test_comparison_preserves_edits_history_and_export_after_reopening(self):
        self.write(self.music[:10 * self.rate] / 8)
        session = Session()
        session.open(self.wav)
        with patch("concertcutter.web.session.extract", wraps=extract) as extraction:
            original = session.analyze(Job("1", "analyze"))
            extraction.assert_called_once()
        comparison = original["comparison"]
        self.assertEqual(comparison["active"], "classic")
        self.assertEqual(original["segments"][1]["kind"], "gap")
        gap = original["segments"][1]
        self.assertEqual(comparison["differences"], [[gap["start"], gap["end"]]])
        self.assertEqual(comparison["preview"], {"tracks": 1, "gaps": 0, "removed": 0})
        audio_id = original["audioId"]
        session.apply(lambda segments: edits.set_title(segments, 0, "A"))
        session.export["selection"] = [2]
        preview = session.select_detection("preview", audio_id)
        self.assertFalse(preview["canUndo"])
        self.assertIsNone(preview["export"]["selection"])
        self.assertEqual(preview["tracks"][0]["title"], "")
        session.apply(lambda segments: edits.set_title(segments, 0, "B"))
        classic = session.select_detection("classic", audio_id)
        self.assertEqual(classic["tracks"][0]["title"], "A")
        self.assertEqual(session.undo()["tracks"][0]["title"], "")
        session.redo()
        self.assertEqual(session.select_detection("preview", audio_id)["tracks"][0]["title"], "B")
        saved = session.save()
        self.assertEqual(project.read(saved).analysis.params["method"], PREVIEW_METHOD)
        session.open(saved)
        self.assertEqual(session.state()["comparison"]["active"], "preview")
        with self.assertRaises(SessionError):
            session.select_detection("classic", audio_id)
        with self.assertRaises(SessionError):
            session.select_detection("unknown", session.audio_id)
        output = session.render({"dir": str(self.wav.parent), "full": True}, Job("2", "export"))
        exported = Analysis.from_json(Path(output["dir"]) / "infos" / "segments.json")
        self.assertEqual(exported.params["method"], PREVIEW_METHOD)
        self.assertEqual([track.title for track in exported.tracks], ["B"])
        classic = session.select_detection("classic", session.audio_id)
        self.assertEqual(classic["export"]["selection"], [2])
        self.assertEqual(classic["tracks"][0]["title"], "A")
        session.open(self.wav)
        self.assertNotIn("comparison", session.state())

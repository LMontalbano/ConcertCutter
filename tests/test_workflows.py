"""Régressions lors des changements de concert et des réexports."""
from __future__ import annotations

import contextlib
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from concertcutter import cancel, cli, edits, project, render
from concertcutter.segment import Analysis, Segment
from concertcutter.web.jobs import Job
from concertcutter.web.session import Session, SessionError


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(project, "store", return_value=self.root / "work"))
        self.a, self.b = self.root / "a.wav", self.root / "b.wav"
        sf.write(self.a, np.zeros(48000), 8000)
        sf.write(self.b, np.zeros(12000), 8000)
        self.analysis = Analysis(str(self.a), 8000, 1, 6, [
            Segment(0, 2, "music", title="A", number=1),
            Segment(2, 4, "gap"), Segment(4, 6, "music", number=3),
        ])
        self.path = project.path_for(self.a)
        self.work = project.Project(self.analysis)
        self.work.write(self.path)
        self.session = Session()
        self.session.open(self.path)
        self.addCleanup(self.session.save)
        self.out = self.root / "export"

    def rename(self):
        self.session.apply(lambda seq: edits.set_title(seq, 0, "Ouverture"))

    def test_change_flushes_edits_and_stale_timer_cannot_write_again(self):
        s = self.session
        self.rename()
        timer = s._save_timer
        self.assertEqual(s.save_status()["saveState"], "pending")
        s.open(self.b)
        self.assertEqual(project.read(self.path).analysis.tracks[0].title, "Ouverture")
        s.open(self.path)
        with patch.object(project.Project, "write") as write:
            timer.function()
            write.assert_not_called()
        self.assertEqual(s.save_status()["saveState"], "idle")

    def test_reopening_same_project_reads_pending_changes(self):
        self.rename()
        self.session.open(self.path)
        self.assertEqual(self.session.analysis.tracks[0].title, "Ouverture")

    def test_failed_save_keeps_project_and_last_confirmed_time(self):
        s = self.session
        self.rename()
        stamp = s.saved
        with patch.object(project.Project, "write", side_effect=OSError("disk full")):
            with self.assertRaises(SessionError):
                s.open(self.b)
        self.assertEqual(s.source, self.a)
        self.assertEqual(s.analysis.tracks[0].title, "Ouverture")
        self.assertEqual(s.saved, stamp)
        self.assertEqual(s.save_status()["saveState"], "failed")
        s.open(self.b)
        self.assertEqual(project.read(self.path).analysis.tracks[0].title, "Ouverture")

    def test_autosave_updates_status_and_timestamp(self):
        s = self.session
        with patch("concertcutter.web.session.SAVE_DELAY_S", .05):
            self.rename()
            timer = s._save_timer
            if timer:
                timer.join(3)
        self.assertTrue(s.saved)
        self.assertEqual(s.saved, project.read(self.path).saved)
        self.assertEqual(s.save_status()["saveState"], "idle")
        self.assertEqual(project.read(self.path).analysis.tracks[0].title, "Ouverture")

    def test_new_source_and_legacy_project_get_their_own_export_state(self):
        s = self.session
        first = s.audio_id
        for other in (self.b, self.path):
            s.export.update(selection=[3], video_montage={"enabled": True}, dir="old")
            s.allow_image([self.a])
            s.open(other)
            self.assertFalse(s.allowed_images)
            self.assertIsNone(s.export["selection"])
            self.assertIsNone(s.export["video_montage"])
            self.assertEqual(s.export["dir"], "")
            self.assertGreater(s.audio_id, first)
            first = s.audio_id

    def test_video_and_audio_settings_survive_each_other_and_failed_export(self):
        s = self.session
        video = {"enabled": True, "library": [], "selectedTracks": [1]}
        audio_choice = dict(dir=str(self.out), tracks=True, video_montage=None,
                            selection=[3], crossfade=1.5)
        video_choice = dict(dir=str(self.out), video_full=True, video_montage=video,
                            selection=[1], crossfade=0)
        job = Job("id", "export")
        with patch("concertcutter.web.session.render", return_value={}):
            s.render(audio_choice, job)
            s.render(video_choice, job)
            self.assertEqual(s.export["selection"], [3])
            self.assertEqual(s.export["crossfade"], 1.5)
            s.render(audio_choice, job)
        with patch("concertcutter.web.session.render", side_effect=cancel.Cancelled):
            with self.assertRaises(cancel.Cancelled):
                s.render(dict(video_choice, video_montage={"enabled": False}), job)
        s.save()
        s.open(self.path)
        self.assertEqual(s.export["video_montage"], video)
        self.assertEqual(s.export["selection"], [3])
        self.assertFalse(s.export["tracks"])
        self.assertFalse(s.export["video_full"])

    def test_short_source_refused_before_relocation_plan_and_export(self):
        with self.assertRaisesRegex(SessionError, "1, 3"):
            self.session.open(self.path, source=self.b)
        self.assertEqual(self.session.source, self.a)
        self.analysis.source = str(self.b)
        for action in (render.check_output, render.render):
            with self.assertRaisesRegex(ValueError, "1, 3"):
                action(self.analysis, self.out)
        self.assertFalse(self.out.exists())

    def test_cancel_during_read_or_final_copy_preserves_every_previous_byte(self):
        render.render(self.analysis, self.out)

        def contents():
            return {p.relative_to(self.out): p.read_bytes()
                    for p in self.out.rglob("*") if p.is_file()}

        before = contents()
        for name in ("read_span", "_link_or_copy"):
            stop = threading.Event()
            original = getattr(render, name)

            def interrupt(*args):
                result = original(*args)
                if name == "read_span" or (Path(args[0]).name == render.MANIFEST
                                           and Path(args[0]).parent.parent.name == "new"):
                    stop.set()
                return result

            with patch.object(render, name, side_effect=interrupt):
                with self.assertRaises(cancel.Cancelled):
                    render.render(self.analysis, self.out, replace=True,
                                  params=render.RenderParams(selection=(3,)),
                                  should_stop=stop.is_set)
            self.assertEqual(before, contents())
            self.assertFalse(list(self.root.glob(".export-export-*")))

    def test_only_uses_real_numbers_including_ranges(self):
        segments = self.root / "segments.json"
        self.analysis.to_json(segments)
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["render", str(segments), "--only", "3", "-d", str(self.out)])
        self.assertEqual(code, 0)
        self.assertTrue(list((self.out / "a" / "audio").glob("03*.wav")))
        self.assertEqual(cli._selection("1,3-4", {1, 3, 4}), (1, 3, 4))
        for selection in ("2", "1-3"):
            with self.assertRaisesRegex(SystemExit, "2"):
                cli._selection(selection, {1, 3})

    def test_peak_warning_before_pcm_conversion_for_album_and_video(self):
        samples = .9 * np.sin(2 * np.pi * 440 * np.arange(48000) / 8000)
        sf.write(self.a, samples, 8000, subtype="PCM_16")
        params = render.RenderParams(pad_start_s=0, pad_end_s=0, crossfade_s=1)
        result = render.render(self.analysis, self.out, params=params)
        self.assertLess(max(track["peak"] for track in result["tracks"]), 1)
        warning, = result["warnings"]
        self.assertEqual(warning.key, "server.mix_clipping")
        self.assertEqual(warning.params["name"], params.audio_name)
        # La sinusoïde passe par zéro au milieu exact du fondu.
        self.assertAlmostEqual(float(warning.params["time"]), 1.5, delta=.02)
        self.assertGreater(float(warning.params["db"]), 2)
        clips = (dict(start=0, end=2, sourceStart=0, sourceEnd=2, trackNumber=1),
                 dict(start=1, end=3, sourceStart=4, sourceEnd=6, trackNumber=3))
        movie = render.RenderParams(write_full=False, write_tracks=False,
                                    video_full=True, audio_clips=clips)
        with patch.object(render, "_check_video"), patch.object(render.video, "write_video"):
            video = render.render(self.analysis, self.root / "mp4", params=movie)
        self.assertEqual(video["warnings"][0].params["name"], movie.video_name)
        sf.write(self.a, samples / 2, 8000, subtype="PCM_16")
        quiet = render.render(self.analysis, self.out, params=params, replace=True)
        self.assertEqual(quiet["warnings"], [])

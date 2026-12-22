"""L'état d'une séance : un concert ouvert, et ce qu'on lui a fait.

C'est ce que `ui/app.py` tenait dans ses attributs. Rien n'y est graphique :
le fichier source, la segmentation, les descripteurs, l'historique
d'annulation, les réglages, la destination du dernier export. Le serveur ne
fait qu'exposer ces opérations ; le navigateur ne détient rien.

**L'annulation vit ici**, et non côté navigateur. Elle porte sur la liste de
segments, qui est la seule chose que l'édition modifie — la faire vivre dans
le front obligerait à y recopier les règles de `edits.py` pour savoir ce qu'une
opération a changé, ou à renvoyer l'état entier dans les deux sens.

Un verrou protège l'ensemble : le serveur est multi-fils, et une analyse qui se
termine pendant qu'on déplace une frontière écrirait sinon par-dessus.
"""

from __future__ import annotations

from ..i18n import Message, error_message

import logging
import math
import mimetypes
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import numpy as np

from .. import edits, peaks, project, video
from ..audio import envelope, probe
from ..detect_hmm import PREVIEW_METHOD, HmmParams, analyze, refine_boundary
from ..history import History
from ..render import (
    ExportConflict, RenderParams, check_output, concert_dir, render, unique_dir,
    validate_source,
)
from ..segment import GAP, MUSIC, Analysis
from ..spectral import SpectralFeatures, extract
from .jobs import Job

# Délai avant d'écrire le travail en cours. Assez long pour regrouper la rafale
# d'un « tout décocher », assez court pour qu'une fermeture brutale ne coûte
# qu'un geste.
SAVE_DELAY_S = 2.0

DEFAULT_SETTINGS = {
    "min_gap": HmmParams().min_gap_s,
    "min_song": HmmParams().min_song_s,
    "expected": 0,          # 0 = on ne contraint pas le nombre de morceaux
    "pad_start": RenderParams().pad_start_s,
    "pad_end": RenderParams().pad_end_s,
    "fade_ms": RenderParams().fade_ms,
}

SETTING_LIMITS = {
    "min_gap": (0.1, 3600.0, Message('server.minimum_gap')),
    "min_song": (1.0, 7200.0, Message('server.minimum_track')),
    "expected": (0.0, 10_000.0, Message('server.expected_tracks')),
    "pad_start": (0.0, 60.0, Message('settings.lead_in')),
    "pad_end": (0.0, 60.0, Message('settings.tail')),
    "fade_ms": (0.0, 10_000.0, Message('settings.fades')),
}

# Aucune sortie n'est cochée d'avance, pas même les deux audio. Elles
# l'étaient, et l'export partait donc avec un WAV du concert entier et
# vingt-cinq fichiers de morceaux même quand on n'était venu chercher qu'une
# vidéo : on décochait avant de choisir. La fenêtre demande maintenant ce
# qu'on veut écrire au lieu de le supposer — « Exporter » reste éteint tant
# qu'aucune case n'est prise, avec la phrase qui le dit.
#
# Voir `NOT_REMEMBERED` juste dessous : ces quatre cases-là ne se retiennent
# nulle part, sans quoi ce départ ne vaudrait que pour un concert jamais
# ouvert auparavant.
DEFAULT_EXPORT = {
    "dir": "", "image": "", "images": [], "crossfade": 0.0,
    # Le fondu de la vidéo du concert entier, distinct de celui du WAV : ce
    # sont deux documents, et rien n'oblige à les enchaîner pareil.
    "video_crossfade": 0.0,
    "slide_fade": video.SLIDE_FADE_S, "selection": None,
    "full": False, "tracks": False, "video_full": False, "video_tracks": False,
    "one_per_track": False,
    "video_montage": None,
}

# Les quatre sorties ne se retiennent pas d'un travail à l'autre : elles
# repartent décochées, y compris quand le projet rouvert garde la trace de son
# dernier export. Un projet enregistré avant ce changement porte
# « full: true, tracks: true » ; sans cette exception, il les ramènerait et la
# fenêtre recocherait toute seule ce qu'on venait de lui retirer.
#
# Le reste de la reprise tient : la destination, les fonds, l'ordre, les durées
# de fondu reviennent comme avant. C'est bien ce qu'on refait à l'identique —
# ce qu'on écrit, on le redemande.
NOT_REMEMBERED = ("full", "tracks", "video_full", "video_tracks")


class SessionError(Exception):
    """Demande refusée, avec la phrase à montrer."""


class MissingSource(SessionError):
    """Le projet est lisible, mais son enregistrement n'est plus là.

    Distincte des autres refus parce que la suite l'est aussi : un disque
    externe débranché, un dossier rangé autrement, et le chemin noté dans le
    projet ne désigne plus rien. Le travail, lui, est intact — le perdre pour
    cette raison serait absurde, donc l'interface propose de désigner
    l'enregistrement au lieu d'afficher une erreur.
    """

    def __init__(self, source: Path, project_path: Path | None = None) -> None:
        super().__init__(Message('server.the_recording_for_this_project_could_not_be', p0=str(source)))
        self.source = source
        self.project_path = project_path
        self.job_payload = {
            "missing": str(source),
            "project": str(project_path) if project_path else "",
        }


class Session:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.source: Path | None = None
        self.audio_id = 0
        self.analysis: Analysis | None = None
        self._alternative: Analysis | None = None
        self._alternative_history = History()
        self._alternative_export = dict(DEFAULT_EXPORT)
        self.features: SpectralFeatures | None = None
        # L'enveloppe est tenue à part des descripteurs : ceux-ci ne sortent
        # que d'une analyse complète, alors que la forme d'onde doit s'afficher
        # dès l'ouverture du fichier — et à la reprise d'un projet, où l'on ne
        # réanalyse pas.
        self.levels: np.ndarray = np.zeros(0)
        self.levels_fps = 4.0
        self.duration = 0.0
        self.samplerate = 44100
        self.channels = 2
        self.history = History()
        self.settings = dict(DEFAULT_SETTINGS)
        self.export = dict(DEFAULT_EXPORT)
        self.warnings: list[str] = []
        self.saved = ""
        self._save_state = "idle"
        # Les fonds vidéo que l'utilisateur a effectivement désignés. Les
        # afficher en vignette demande de les servir au navigateur, et servir
        # un chemin quelconque rouvrirait la lecture de disque que le jeton
        # ferme. On ne sert donc que ce qui est passé par le sélecteur, ou par
        # un projet relu.
        self.allowed_images: set[str] = set()
        self._save_timer: threading.Timer | None = None
        self._peaks_gate = threading.BoundedSemaphore(2)
        self._peaks_cache: OrderedDict[tuple, np.ndarray] = OrderedDict()

    # -- ouverture ---------------------------------------------------------

    def audio_source(self, audio_id: str | None) -> Path | None:
        """Une requête tardive du lecteur précédent ne doit pas recevoir le nouveau WAV."""
        with self._lock:
            if audio_id is not None and audio_id != str(self.audio_id):
                return None
            return self.source

    def open(self, path: str | Path, job: Job | None = None,
             source: str | Path | None = None) -> None:
        """Ouvre un WAV, ou reprend un travail enregistré.

        Les deux passent par la même porte parce que l'utilisateur ne fait pas
        la différence : il désigne un fichier. Un `.ccproj.json` rapporte sa
        segmentation et ses réglages, un WAV n'apporte que son enveloppe.
        """
        path = Path(path)
        if not path.exists():
            raise SessionError(Message('server.file_not_found_value', p0=str(path)))
        if path.suffix.lower() == ".json" or path.name.endswith(project.SUFFIX):
            # La reprise demandée peut être précisément le fichier à écrire.
            with self._lock:
                self._flush_changes()
            self._open_project(path, job, source)
        else:
            self._open_source(path, None, job)

    def _open_project(self, path: Path, job: Job | None,
                      source: str | Path | None) -> None:
        try:
            found = project.read(path)
        except project.Unreadable as failure:
            raise SessionError(error_message(failure)) from failure
        wav = Path(source) if source else found.source
        if not wav.exists():
            raise MissingSource(found.source, path)
        # Une relocalisation ne change pas seulement le lecteur : la source
        # sérialisée dans l'analyse est celle que le rendu relira ensuite.
        found.analysis.source = str(wav.resolve())
        if found.alternative is not None:
            found.alternative.source = found.analysis.source
        self._open_source(wav, found, job)

    def _open_source(self, path: Path, work: project.Project | None,
                     job: Job | None) -> None:
        info = probe(path)
        analysis = work.analysis if work else None
        alternative = work.alternative if work else None
        if analysis is not None:
            try:
                validate_source(analysis.tracks, info.duration)
                if alternative is not None:
                    validate_source(alternative.tracks, info.duration)
            except ValueError as failure:
                raise SessionError(error_message(failure)) from failure
        if job is not None:
            job.phase = Message('server.importing')
        # Ne remplacer la séance que lorsque le nouveau WAV est lisible.
        levels, fps = envelope(path)
        with self._lock:
            self._flush_changes()
            if self.source is not None or work is not None:
                # Préserver seulement les options choisies avant le premier import.
                self.settings = dict(DEFAULT_SETTINGS)
            self.audio_id += 1
            self.source = path
            self.samplerate = info.samplerate
            self.channels = info.channels
            self.duration = info.duration
            self.analysis = analysis
            self._alternative = alternative
            self._alternative_history.clear()
            self._alternative_export = dict(DEFAULT_EXPORT)
            self.features = None
            self.levels, self.levels_fps = levels, fps
            self._peaks_cache.clear()
            self.warnings = list(analysis.params.get("warnings", [])) if analysis else []
            self.history.clear()
            self.saved = ""
            self.export = dict(DEFAULT_EXPORT)
            self.allowed_images.clear()
            if work is not None:
                self._apply_settings(work.settings)
                self.export = self._restore_export(work.export)
                if alternative is not None:
                    self._alternative_export = self._restore_export(work.alternative_export)
                self.saved = work.saved

    # -- analyse -----------------------------------------------------------

    def params(self) -> HmmParams:
        """Réglages de détection tels que l'écran Options les a laissés."""
        expected = int(self.settings.get("expected") or 0)
        return HmmParams(
            min_gap_s=float(self.settings["min_gap"]),
            min_song_s=float(self.settings["min_song"]),
            expected_tracks=expected or None,
        )

    def analyze(self, job: Job) -> dict:
        with self._lock:
            source, audio_id = self.source, self.audio_id
            features = self.features
            params = self.params()
        if source is None:
            raise SessionError(Message('server.no_recording_is_open'))
        if features is None or abs(features.fps - 1.0 / params.frame_s) > 1e-6:
            job.phase = Message('server.extracting_audio_features')
            features = extract(source, frame_s=params.frame_s)
        job.phase = Message('server.detecting_tracks')
        # L'extraction du WAV, de loin la plus coûteuse, est partagée.
        # Les deux décodeurs lisent les mêmes trames sans les modifier.
        with ThreadPoolExecutor(max_workers=1) as pool:
            preview = pool.submit(analyze, source, params, features=features, preview=True)
            found = analyze(source, params, features=features)
            try:
                alternative = preview.result()
            except Exception:
                # La Preview est facultative. Une panne de ce décodeur ne
                # doit pas faire perdre le résultat de l'analyse classique.
                logging.exception("Échec de la détection spectrale")
                alternative = None

        with self._lock:
            if self.audio_id != audio_id:
                raise SessionError(Message('server.the_concert_changed_during_analysis'))
            self.analysis = found
            self._alternative = alternative
            self._alternative_history.clear()
            self._alternative_export = dict(DEFAULT_EXPORT)
            self.features = features
            self.duration = found.duration
            self.levels = features.rms_db
            self.levels_fps = features.fps
            self._peaks_cache.clear()
            self.warnings = list(found.params.get("warnings", []))
            self.history.clear()  # une nouvelle analyse rend l'historique caduc
            self.touch()
        return self.state()

    def select_detection(self, method: str, audio_id: int) -> dict:
        """Bascule sans recalcul. Les numéros de piste dépendent du découpage."""
        with self._lock:
            if (audio_id != self.audio_id or method not in ("classic", "preview")
                    or self.analysis is None or self._alternative is None):
                raise SessionError(Message("server.detection_unavailable"))
            if method != _method(self.analysis):
                self.analysis, self._alternative = self._alternative, self.analysis
                self.history, self._alternative_history = self._alternative_history, self.history
                self.export, self._alternative_export = self._alternative_export, self.export
                self.warnings = list(self.analysis.params.get("warnings", []))
                self.touch()
            return self.state()

    # -- édition -----------------------------------------------------------

    def apply(self, operation) -> dict:
        """Applique une opération de `edits` et rend le nouvel état.

        Toute la couture tient ici : mémoriser l'état d'avant, remplacer les
        segments, réenregistrer le travail.
        """
        with self._lock:
            if self.analysis is None:
                raise SessionError(Message('server.no_segmentation_to_edit'))
            try:
                segments = operation(self.analysis.segments)
            except edits.EditError as refusal:
                raise SessionError(error_message(refusal)) from refusal
            self.history.push(self.analysis.snapshot())
            self.analysis.segments = segments
            self.analysis.assign_numbers()
            self.touch()
        return self.state()

    def undo(self) -> dict:
        return self._rewind(self.history.undo, Message('server.nothing_to_undo'))

    def redo(self) -> dict:
        return self._rewind(self.history.redo, Message('server.nothing_to_redo'))

    def _rewind(self, step, empty: str) -> dict:
        with self._lock:
            if self.analysis is None:
                raise SessionError(empty)
            state = step(self.analysis.snapshot())
            if state is None:
                raise SessionError(empty)
            self.analysis.segments = state
            self.touch()
        return self.state()

    def refine(self, index: int) -> dict:
        """Recale la frontière `index` sur l'attaque la plus proche.

        Ne demande que l'enveloppe, donc marche dès que la forme d'onde est à
        l'écran — analyse ou pas, travail repris ou pas. Voir
        `detect_hmm.refine_boundary` : le recalage n'a jamais lu que le niveau.
        """
        with self._lock:
            if self.analysis is None:
                raise SessionError(Message('server.no_segmentation'))
            if not len(self.levels):
                raise SessionError(Message('server.the_waveform_has_not_loaded_yet'))
            segments = self.analysis.segments
            if not (0 <= index < len(segments) - 1):
                raise SessionError(Message('server.unknown_boundary'))
            entering = segments[index + 1].kind == MUSIC
            here = segments[index].end
            moment = refine_boundary(self.levels, self.levels_fps, here,
                                     entering, self.params())
        # Un recalage qui ne déplace rien n'est pas un geste : sur un concert
        # qu'on vient d'analyser, toutes les frontières sont déjà là où le
        # détecteur les a recalées. Le dire, plutôt que d'empiler dans
        # l'historique une annulation qui ne défait rien.
        if abs(moment - here) < 1e-6:
            raise SessionError(Message('server.this_cut_is_already_on_the_onset'))
        return self.apply(
            lambda current: edits.move_boundary(current, index, moment))

    # -- tracé -------------------------------------------------------------

    def envelope_heights(self) -> np.ndarray:
        """L'enveloppe entière, en hauteurs prêtes à tracer.

        Quatre points par seconde : 30 000 valeurs pour deux heures, soit
        120 Ko en Float32. C'est de quoi dessiner le ruban du concert *et* les
        vignettes de chaque morceau sans relire le disque.
        """
        with self._lock:
            return peaks.to_height(self.levels).astype(np.float32)

    def window_heights(self, start: float, duration: float,
                       width: int) -> np.ndarray:
        with self._lock:
            levels, fps = self.levels, self.levels_fps
            source, rate = self.source, self.samplerate
            key = (str(source), round(start, 3), round(duration, 3), width,
                   len(levels), fps)
            cached = self._peaks_cache.get(key)
            if cached is not None:
                self._peaks_cache.move_to_end(key)
                return cached.copy()
        # Les connexions HTTP sont multi-fils. Deux lectures fines suffisent à
        # garder l'interface fluide ; au-delà, les zooms périmés ne doivent pas
        # lancer autant de lectures concurrentes du même gros fichier.
        with self._peaks_gate:
            found = peaks.columns(levels, fps, start, duration, width,
                                  source=source, samplerate=rate)
        with self._lock:
            self._peaks_cache[key] = found
            self._peaks_cache.move_to_end(key)
            while len(self._peaks_cache) > 12:
                self._peaks_cache.popitem(last=False)
        return found.copy()

    # -- export ------------------------------------------------------------

    def render_params(self, choice: dict, analysis: Analysis | None = None,
                      language: str = "fr") -> RenderParams:
        montage = choice.get("video_montage")
        has_montage = isinstance(montage, dict) and bool(montage.get("enabled", True))
        # Avant la sélection : celle d'un montage se déduit de ses plans, et un
        # plan périmé la rendrait fausse elle aussi — le message doit nommer la
        # cause, pas le symptôme.
        if has_montage:
            _check_montage(montage.get("audioClips") or (),
                           analysis if analysis is not None else self.analysis)
        selection = self._selection(choice.get("selection"), analysis)

        video_full = _flag(choice, "video_full")
        video_tracks = _flag(choice, "video_tracks")
        if has_montage:
            if "full" in montage:
                video_full = bool(montage.get("full"))
            if "tracks" in montage:
                video_tracks = bool(montage.get("tracks"))
            video_clips = tuple(montage.get("clips") or ())
            audio_clips = tuple(montage.get("audioClips") or ())
            video_title_overlay = bool(montage.get("titleOverlay", True))
            video_title_position = str(montage.get("titlePosition", "bottom"))
            transition_fade = float(montage.get("transitionFade", choice.get("slide_fade", video.SLIDE_FADE_S)))
            images = list(montage.get("library") or [])
            if not images and video_clips:
                images = list(dict.fromkeys(c["image"] for c in video_clips if c.get("image")))
            track_trims = {}
            if isinstance(montage.get("trackTrims"), dict):
                for k, v in montage["trackTrims"].items():
                    try:
                        num = int(k)
                        ts = float(v.get("trimStart", 0.0))
                        te = float(v.get("trimEnd", 0.0))
                        track_trims[num] = (max(0.0, ts), max(0.0, te))
                    except (ValueError, TypeError):
                        pass
        else:
            video_clips = ()
            audio_clips = ()
            video_title_overlay = True
            video_title_position = "bottom"
            transition_fade = (video.SLIDE_FADE_S if choice.get("slide_fade") is None
                               else choice["slide_fade"])
            images = choice.get("images")
            track_trims = {}

        return RenderParams(
            fade_ms=_bounded(self.settings["fade_ms"], Message('settings.fades'), 0.0, 10_000.0),
            pad_start_s=_bounded(self.settings["pad_start"], Message('settings.lead_in'), 0.0, 60.0),
            pad_end_s=_bounded(self.settings["pad_end"], Message('settings.tail'), 0.0, 60.0),
            crossfade_s=_bounded(choice.get("crossfade") or 0.0,
                                 Message('server.crossfade'), 0.0, 60.0),
            video_crossfade_s=_bounded(_video_crossfade(choice),
                                       Message('server.video_crossfade'), 0.0, 60.0),
            write_full=_flag(choice, "full"),
            write_tracks=_flag(choice, "tracks"),
            video_full=video_full,
            video_tracks=video_tracks,
            video_image=(choice.get("image") or (images[0] if images else None)),
            video_images=_images(images),
            video_slide_fade_s=_bounded(transition_fade, Message('server.image_transition'), 0.0, 60.0),
            video_one_per_track=_flag(choice, "one_per_track"),
            video_clips=video_clips,
            audio_clips=audio_clips,
            video_title_overlay=video_title_overlay,
            video_title_position=video_title_position,
            selection=selection,
            track_trims=track_trims,
            language=language,
        )

    def _selection(self, selection, analysis: Analysis | None) -> tuple[int, ...] | None:
        if selection is None:
            return None
        if not isinstance(selection, (list, tuple)) or not selection:
            raise SessionError(Message('server.choose_at_least_one_track_to_export'))
        if analysis is None:
            analysis = self.analysis
        allowed = {track.number for track in analysis.tracks} if analysis else set()
        numbers: list[int] = []
        for value in selection:
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(float(value)) or int(value) != value:
                raise SessionError(Message('server.the_track_selection_is_invalid'))
            numbers.append(int(value))
        if len(set(numbers)) != len(numbers) or not set(numbers) <= allowed:
            raise SessionError(Message('server.the_selection_contains_an_unknown_track'))
        return tuple(numbers)

    def plan_export(self, choice: dict, language: str = "fr") -> dict:
        """Prépare l'export sans rien écrire, et dit ce qu'il rencontrerait.

        Le contrôle se fait à blanc : un export précédent ne doit pas être
        détruit pendant qu'on demande à l'utilisateur ce qu'il veut en faire.
        """
        with self._lock:
            if self.analysis is None:
                raise SessionError(Message('server.nothing_to_export'))
            analysis = self.analysis
        directory = choice.get("dir") or ""
        if not directory:
            raise SessionError(Message('server.choose_a_destination_folder'))
        # Le concert reçoit son propre dossier dans l'emplacement choisi : on
        # désigne un emplacement une fois, sans préparer un dossier vierge à
        # chaque export.
        target = concert_dir(directory, analysis)
        params = self.render_params(choice, analysis, language)
        titles = [track.title for track in analysis.tracks]
        try:
            check_output(analysis, target, titles, params)
        except ExportConflict as conflict:
            return {
                "target": str(target), "conflict": True,
                "proposed": str(unique_dir(target)),
                "overwritten": len(conflict.overwritten),
                "leftovers": len(conflict.leftovers),
            }
        except (ValueError, OSError) as failure:
            raise SessionError(error_message(failure)) from failure
        return {"target": str(target), "conflict": False}

    def render(self, choice: dict, job: Job, language: str = "fr") -> dict:
        with self._lock:
            if self.analysis is None:
                raise SessionError(Message('server.nothing_to_export'))
            analysis = self.analysis
        params = self.render_params(choice, analysis, language)
        titles = [track.title for track in analysis.tracks]
        target = Path(choice.get("target") or concert_dir(choice["dir"], analysis))
        replace = bool(choice.get("replace"))

        wanted = (len(params.selection) if params.selection is not None
                  else len(analysis.tracks))
        job.total = wanted * (2 if params.video_tracks else 1) + int(params.video_full)
        job.phase = Message('server.exporting')

        def tick(done: int, total: int, name: str) -> None:
            job.done, job.total, job.phase = done, total, name

        result = render(analysis, target, titles, params, on_progress=tick,
                        replace=replace, should_stop=job.stop.is_set)
        # Le formulaire audio désactive la vidéo pour cette demande seulement.
        # Les valeurs de remplissage de l'autre formulaire ne sont pas des choix.
        with self._lock:
            if self.analysis is analysis:
                keys = {"dir"}
                if params.write_full or params.write_tracks:
                    keys.update(("selection", "crossfade"))
                if params.write_video:
                    keys.update(("image", "images", "video_crossfade", "slide_fade",
                                 "one_per_track", "video_montage"))
                self.export.update({key: choice[key] for key in keys if key in choice})
                self.touch()
        return {"dir": str(target), **{k: v for k, v in result.items()
                                       if isinstance(v, (int, str, list))}}

    # -- travail en cours --------------------------------------------------

    def touch(self) -> None:
        """Programme l'enregistrement du travail, quelques secondes plus tard.

        Différé, pas immédiat : décocher vingt-cinq segments d'affilée écrirait
        vingt-cinq fois le même fichier.
        """
        with self._lock:
            if self.analysis is None or self.source is None:
                return
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_state = "pending"

            def deferred() -> None:
                with self._lock:
                    if self._save_timer is timer:
                        self.save()

            timer = threading.Timer(SAVE_DELAY_S, deferred)
            timer.daemon = True
            self._save_timer = timer
            timer.start()

    def _flush_changes(self) -> None:
        if self._save_state != "idle" and self.save() is None:
            raise SessionError(Message("server.save_before_open_failed"))

    def save_status(self) -> dict:
        with self._lock:
            return {"audioId": self.audio_id, "saved": self.saved,
                    "saveState": self._save_state}

    def save(self) -> Path | None:
        # Sérialiser la courte écriture JSON avec les éditions et les ouvertures.
        with self._lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
            if self.analysis is None or self.source is None:
                return None
            work = project.Project(analysis=self.analysis,
                                   alternative=self._alternative,
                                   alternative_export=self._alternative_export,
                                   settings=dict(self.settings),
                                   export=dict(self.export))
            try:
                written = work.write(project.path_for(self.source))
            except OSError:
                self._save_state = "failed"
                return None
            self.saved = work.saved
            self._save_state = "idle"
            project.prune()
            return written

    def save_for_restart(self) -> Path | None:
        """Sauvegarde stricte utilisée avant de céder la place à un nouvel exe."""
        with self._lock:
            active = self.analysis is not None and self.source is not None
        saved = self.save()
        if active and saved is None:
            raise SessionError(Message("update.save_failed"))
        return saved

    def recent(self) -> list[dict]:
        """Les travaux en cours, en sautant ceux qu'on ne sait plus lire.

        Chaque fichier est rattrapé pour lui-même. C'est une liste, pas une
        transaction : un point de reprise abîmé — un disque qui a lâché au
        milieu d'une écriture, un fichier corrigé à la main et réenregistré
        dans un autre encodage — doit coûter sa propre ligne, et pas les dix-
        neuf autres. L'écran d'accueil perdait tout pour un seul mauvais.
        """
        found = []
        for path in project.recent()[:10]:
            try:
                work = project.read(path)
            except Exception:  # noqa: BLE001 — un travail illisible se saute
                continue
            found.append({
                "path": str(path), "name": work.name, "saved": work.saved,
                "tracks": len(work.analysis.tracks),
            })
        return found

    # -- réglages ----------------------------------------------------------

    def _apply_settings(self, saved: dict) -> None:
        for name in DEFAULT_SETTINGS:
            if name in saved:
                number = _number(saved[name], DEFAULT_SETTINGS[name])
                low, high, _label = SETTING_LIMITS[name]
                if not math.isfinite(number) or not low <= number <= high:
                    number = float(DEFAULT_SETTINGS[name])
                if name == "expected":
                    number = int(number) if int(number) == number else 0
                self.settings[name] = number

    def allow_image(self, paths) -> list[str]:
        """Autorise l'affichage de ces images, et rend celles qui existent."""
        found = []
        with self._lock:
            for path in paths:
                candidate = Path(str(path))
                if candidate.is_file():
                    self.allowed_images.add(str(candidate.resolve()))
                    found.append(str(candidate))
        return found

    def image_bytes(self, path: str) -> tuple[bytes, str]:
        """Une image de fond, pour la vignette. Refuse tout le reste."""
        target = Path(path)
        with self._lock:
            known = str(target.resolve()) in self.allowed_images
        if not known or not target.is_file():
            raise SessionError(Message('server.this_image_was_not_selected_for_export'))
        kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if not kind.startswith("image/"):
            raise SessionError(Message('server.this_file_is_not_an_image'))
        return target.read_bytes(), kind

    def _restore_export(self, saved: dict) -> dict:
        """Retrouve la destination et la forme du dernier export.

        C'est la moitié du travail de reprise : refaire le même export au même
        endroit est le geste qui suit presque toujours la reprise. Les quatre
        cases de sortie font exception — voir `NOT_REMEMBERED`.
        """
        restored = dict(DEFAULT_EXPORT)
        for name in DEFAULT_EXPORT:
            if name in saved and name not in NOT_REMEMBERED:
                restored[name] = saved[name]
        # Un travail enregistré avant que la vidéo ait son propre fondu n'en
        # porte qu'un : il valait alors pour les deux sorties, et le laisser
        # retomber à zéro retirerait sans le dire un enchaînement voulu.
        if "video_crossfade" not in saved and "crossfade" in saved:
            restored["video_crossfade"] = saved["crossfade"]
        # Un travail repris rapporte ses fonds : ils doivent redevenir
        # affichables, sinon la fenêtre d'export les listerait sans vignette.
        images = list(restored.get("images") or [])
        montage = restored.get("video_montage")
        if isinstance(montage, dict) and montage.get("library"):
            images.extend(montage["library"])
        self.allow_image(images)
        return restored

    def update_settings(self, wanted: dict) -> dict:
        clean: dict[str, float | int] = {}
        for name, value in wanted.items():
            if name not in SETTING_LIMITS:
                continue
            low, high, label = SETTING_LIMITS[name]
            number = _bounded(value, label, low, high)
            if name == "expected":
                if int(number) != number:
                    raise SessionError(Message('server.expected_tracks_must_be_an_integer'))
                clean[name] = int(number)
            else:
                clean[name] = number
        with self._lock:
            self.settings.update(clean)
            self.touch()
        return dict(self.settings)

    # -- état ---------------------------------------------------------------

    def state(self) -> dict:
        """Tout ce que l'écran principal affiche, en une seule réponse.

        Un état entier plutôt que des différences : une segmentation fait
        quelques dizaines de segments, donc l'envoyer en entier coûte moins
        qu'un aller-retour de plus, et supprime toute une classe de
        désynchronisations entre ce qu'on voit et ce qui est.
        """
        with self._lock:
            analysis = self.analysis
            payload = {
                "source": str(self.source) if self.source else "",
                "name": self.source.stem if self.source else "",
                "duration": self.duration,
                "samplerate": self.samplerate,
                "channels": self.channels,
                "levelsFps": self.levels_fps,
                "hasLevels": bool(len(self.levels)),
                "hasFeatures": self.features is not None,
                "canUndo": self.history.can_undo,
                "canRedo": self.history.can_redo,
                **self.save_status(),
                "settings": dict(self.settings),
                "export": dict(self.export),
                "warnings": list(self.warnings),
                "video": video.unavailable_reason(),
                "segments": [], "tracks": [],
            }
            if analysis is None:
                return payload
            if self._alternative is not None and _method(self._alternative) != _method(analysis):
                payload["comparison"] = {
                    "active": _method(analysis),
                    _method(analysis): _summary(analysis),
                    _method(self._alternative): _summary(self._alternative),
                    "differences": _differences(analysis, self._alternative),
                }
            numbers = analysis.track_numbers()
            payload["segments"] = [{
                "index": index,
                "start": segment.start,
                "end": segment.end,
                "kind": segment.kind,
                "confidence": segment.confidence,
                "title": segment.title,
                "number": numbers[index],
                "trackTitle": analysis.track_at(index)[1],
                "isTrackStart": analysis.is_track_start(index),
            } for index, segment in enumerate(analysis.segments)]
            payload["tracks"] = [{
                "number": track.number,
                "title": track.title,
                "start": track.start,
                "end": track.end,
                "confidence": track.confidence,
            } for track in analysis.tracks]
            return payload


def _method(analysis: Analysis) -> str:
    return "preview" if analysis.params.get("method") == PREVIEW_METHOD else "classic"


def _summary(analysis: Analysis) -> dict:
    gaps = [s for s in analysis.segments if s.kind == GAP]
    return {"tracks": len(analysis.music_runs()), "gaps": len(gaps),
            "removed": round(sum(s.duration for s in gaps), 3)}


def _differences(first: Analysis, second: Analysis) -> list[list[float]]:
    """Intervalles conservés dans un seul des deux découpages, après édition."""
    differences: list[list[float]] = []
    i = j = 0
    while i < len(first.segments) and j < len(second.segments):
        a, b = first.segments[i], second.segments[j]
        start, end = max(a.start, b.start), min(a.end, b.end)
        if a.kind != b.kind and start < end:
            differences.append([start, end])
        if a.end <= b.end:
            i += 1
        if b.end <= a.end:
            j += 1
    return differences


def _number(value, fallback: float) -> float:
    """Relit un réglage JSON, y compris dans les anciens formats textuels."""
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return float(fallback)


def _bounded(value, label: str, low: float, high: float) -> float:
    try:
        number = float(str(value).replace(",", "."))
    except (TypeError, ValueError) as error:
        raise SessionError(Message('server.value_must_be_a_number', p0=label)) from error
    if not math.isfinite(number) or not low <= number <= high:
        raise SessionError(Message('server.value_must_be_between_value_and_value', p0=label, p1=format(low, 'g'), p2=format(high, 'g')))
    return number


def _video_crossfade(choice: dict):
    """Le fondu de la vidéo, ou celui de l'audio quand la clé manque.

    Une demande venue d'un client plus ancien — ou d'un projet enregistré avant
    que la vidéo ait son propre réglage — ne porte que « crossfade », et il
    valait alors pour les deux sorties. Le faire retomber à zéro retirerait
    sans le dire un enchaînement voulu.
    """
    if choice.get("video_crossfade") is None:
        return choice.get("crossfade") or 0.0
    return choice["video_crossfade"]


# Marge admise entre un plan audio et les bornes de son morceau. Le front
# arrondit au millième ; au-delà de cinq centièmes, ce n'est plus un arrondi
# mais une coupe qui a bougé depuis que le plan a été posé.
MONTAGE_TOLERANCE_S = 0.05


def _check_montage(audio_clips, analysis: Analysis | None) -> None:
    """Refuse un montage dont les plans ne tombent plus dans leurs morceaux.

    Un plan audio fige, au moment où on le pose, le numéro de son morceau et
    la portion lue dans l'enregistrement. Déplacer une coupe, fusionner deux
    morceaux ou relancer l'analyse ensuite ne le met pas à jour : l'export
    sortait alors l'ancien découpage sans rien dire, ou échouait sur « morceau
    inconnu ». L'écran de montage se recale à l'ouverture ; ce contrôle
    garantit qu'aucun montage périmé ne passe, d'où qu'il vienne.
    """
    if not audio_clips or analysis is None:
        return
    spans = {track.number: (track.start, track.end) for track in analysis.tracks}
    for clip in audio_clips:
        try:
            span = spans.get(int(clip["trackNumber"]))
            start, end = float(clip["sourceStart"]), float(clip["sourceEnd"])
        except (KeyError, TypeError, ValueError):
            raise SessionError(Message('server.montage_out_of_date')) from None
        if span is None or start < span[0] - MONTAGE_TOLERANCE_S \
                or end > span[1] + MONTAGE_TOLERANCE_S:
            raise SessionError(Message('server.montage_out_of_date'))


def _flag(choice: dict, name: str) -> bool:
    value = choice.get(name, False)
    if not isinstance(value, bool):
        raise SessionError(Message('server.the_value_option_must_be_true_or_false', p0=str(name)))
    return value


def _images(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or any(
            not isinstance(path, str) or not path for path in value):
        raise SessionError(Message('server.the_image_list_is_invalid'))
    return tuple(value)

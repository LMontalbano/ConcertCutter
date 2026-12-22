"""Test facultatif du lecteur dans WebView2 ou Chromium avec deux WAV temporaires.

Après la compilation web, lancer python -m tools.check_playback sous Windows,
ou fournir le chemin de Chrome comme argument.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from concertcutter.project import Project
from concertcutter.segment import Analysis, Segment
from concertcutter.web import dialogs, server

# Ce script n'est ajouté qu'à une copie temporaire de l'interface compilée.
SCENARIO = """
(async () => {
  const wait = async (condition, name) => {
    const deadline = Date.now() + 8000
    while (Date.now() < deadline) {
      if (condition()) return
      await new Promise(resolve => setTimeout(resolve, 50))
    }
    const audio = document.querySelector('audio')
    throw Error(name + ' (temps=' + audio?.currentTime + ', durée=' + audio?.duration +
      ', état=' + audio?.readyState + ', erreur=' + audio?.error?.code +
      ', document=' + document.visibilityState + ', pause=' + audio?.paused +
      ', message=' + document.querySelector('.toast')?.textContent + ')')
  }
  const get = selector => document.querySelector(selector)
  const report = result => fetch('/api/test-result', {
    method: 'POST', headers: {'X-ConcertCutter-Token': get('meta[name="cc-token"]').content},
    body: JSON.stringify({result}),
  })
  try {
    await wait(() => get('.play-btn'), 'ouverture initiale')
    const audio = get('audio')
    audio.muted = true
    const playing = seconds => !audio.paused && audio.currentTime > .15 &&
      Math.abs(audio.duration - seconds) < .01
    const openNext = async () => {
      const previous = audio.src
      get('header .right .group:nth-of-type(2) button').click()
      await wait(() => audio.src !== previous && audio.paused, 'changement de source')
    }
    get('.play-btn').click()
    await wait(() => playing(9), 'lecture A')
    await openNext()
    await wait(() => get('.listen:not(.thin)'), 'piste B')
    get('.listen:not(.thin)').click()
    await wait(() => playing(5) && audio.currentTime > 1.15, 'lecture piste B')
    // Mesurer le déplacement visible dans un WAV court. Une lecture pilotée
    // uniquement par timeupdate ne produit que quelques positions par seconde.
    const knob = get('.bar-wrapper .knob')
    if (get('.bar-wrapper').clientWidth < 50) throw Error('Fenêtre de test trop étroite')
    const markers = [knob, get('.ribbon .playhead'), get('.card .playhead')]
    const positions = () => markers.map(element => element.getBoundingClientRect().left)
    let previous = positions(), moves = 0, frames = 0
    const start = performance.now()
    while (performance.now() - start < 750) {
      await new Promise(requestAnimationFrame)
      const current = positions()
      if (current.every((x, i) => x > previous[i])) moves++
      previous = current
      frames++
    }
    if (moves < 6 || moves < frames / 2) throw Error('Lecture saccadée ' + moves + '/' + frames)
    get('.play-btn').click()
    // pause() change audio.paused immédiatement. Attendre aussi que l'interface
    // ait traité le dernier timeupdate et l'événement pause.
    await wait(() => audio.paused && !get('.play-btn.playing'), 'pause B')
    const pausedAt = positions()
    await new Promise(requestAnimationFrame)
    await new Promise(requestAnimationFrame)
    if (positions().some((x, i) => x !== pausedAt[i])) throw Error('Le curseur avance pendant la pause')
    get('button.title').dispatchEvent(new MouseEvent('dblclick', {bubbles: true}))
    await wait(() => get('input.title'), 'édition du titre')
    const title = get('input.title')
    title.focus()
    title.value = 'Ouverture'
    title.dispatchEvent(new Event('input', {bubbles: true}))
    title.blur()
    await wait(() => get('.saved-status[role=status]'), 'enregistrement en attente')
    await wait(() => get('.saved-text'), 'confirmation de la sauvegarde')
    await openNext()
    window.dispatchEvent(new KeyboardEvent('keydown', {key: ' '}))
    await wait(() => playing(9), 'retour A au clavier')
    await report('OK ' + moves + '/' + frames)
  } catch (e) { await report(String(e)) }
})()
"""


def run_player(browser: str | None, url: str, folder: Path, done: threading.Event) -> None:
    if browser:
        with subprocess.Popen([
            browser, "--headless", "--window-size=1280,800", "--mute-audio", "--no-first-run",
            "--disable-background-networking", "--disable-sync",
            "--autoplay-policy=no-user-gesture-required",
            f"--user-data-dir={folder / 'profile'}", url,
        ], stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as child:
            try:
                done.wait(40)
            finally:
                if child.poll() is None:
                    child.terminate()
    else:
        # Le scénario ne reçoit pas de geste physique. Limiter ces options
        # au profil de test.
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            "--autoplay-policy=no-user-gesture-required --mute-audio "
            "--disable-background-timer-throttling --disable-renderer-backgrounding "
            "--disable-backgrounding-occluded-windows")
        import webview
        window = webview.create_window("Test ConcertCutter", url, width=1280, height=800, focus=False)

        def invisible():
            # Hide() suspend le chargement du média dans WebView2.
            window.native.Opacity = 0

        window.events.before_show += invisible

        def finish():
            done.wait(40)
            window.destroy()

        webview.start(finish, gui="edgechromium", storage_path=str(folder / "profile"))
    if not done.is_set():
        raise TimeoutError("Le navigateur n'a pas terminé le scénario.")


def main(browser: str | None) -> None:
    with tempfile.TemporaryDirectory(prefix="cc-player-") as tmp:
        folder = Path(tmp)
        os.environ["LOCALAPPDATA"] = tmp
        static = folder / "static"
        shutil.copytree(server.STATIC, static)
        index = static / "index.html"
        html = index.read_text(encoding="utf-8")
        index.write_text(html.replace("</body>", f"<script type='module'>{SCENARIO}</script></body>"),
                         encoding="utf-8")
        a, b = folder / "A.wav", folder / "B.wav"
        for path, seconds, hz in ((a, 9, 440), (b, 5, 880)):
            sf.write(path, .2 * np.sin(2 * np.pi * hz * np.arange(seconds * 8000) / 8000), 8000)
        project = Project(Analysis(str(b), 8000, 1, 5, [
            Segment(0, 1, "gap"), Segment(1, 5, "music", number=1),
        ])).write(folder / "B.ccproj.json")
        httpd, app = server.serve()
        app.session.open(a)
        results = []
        done = threading.Event()

        def post(handler, route, body):
            if route == "/api/test-result":
                results.append(body["result"])
                handler._send({})
                done.set()
            else:
                server.Handler._post(handler, route, body)

        httpd.RequestHandlerClass._post = post
        with httpd, patch.object(server, "STATIC", static), \
                patch.object(dialogs, "ask_wav", side_effect=[str(project), str(a)]):
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                run_player(browser, server.url_for(httpd), folder, done)
            finally:
                httpd.shutdown()
        if len(results) != 1 or not results[0].startswith("OK "):
            raise AssertionError(results)
        print(results[0], "images avec déplacement du curseur, pause, sauvegarde et retour A.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("browser", nargs="?", help="Chemin de Chrome ou Chromium")
    main(parser.parse_args().browser)

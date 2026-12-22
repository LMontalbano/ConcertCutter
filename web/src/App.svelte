<script lang="ts">
  import { t } from './lib/i18n.svelte'
  /* L'assemblage, et les raccourcis.

     Ils sont neutralisés pendant une saisie, faute de quoi taper « c » dans un
     titre de morceau le couperait en deux. */
  import { api, type Job } from './lib/api'
  import { session } from './lib/session.svelte'
  import Header from './components/Header.svelte'
  import Ribbon from './components/Ribbon.svelte'
  import TrackList from './components/TrackList.svelte'
  import EditCard from './components/EditCard.svelte'
  import Transport from './components/Transport.svelte'
  import Empty from './components/Empty.svelte'
  import Busy from './components/Busy.svelte'
  import Options from './components/Options.svelte'
  import ExportChoiceModal from './components/ExportChoiceModal.svelte'
  import ExportDialog from './components/ExportDialog.svelte'
  import VideoMontageModal from './components/VideoMontageModal.svelte'
  import UpdateBanner from './components/UpdateBanner.svelte'

  let audio: HTMLAudioElement
  let exportChoiceOpen = $state(false)
  let exportAudioOpen = $state(false)
  let exportVideoOpen = $state(false)
  let extra = $state<Job | null>(null)

  $effect(() => {
    session.useAudio(audio)
    void session.boot()
  })

  // timeupdate reste utile en arrière-plan et pour les déplacements en pause.
  // À l'écran, lire l'horloge du son à chaque image, même après un saut ou
  // une mise en mémoire tampon, sans extrapoler une position fictive.
  $effect(() => {
    if (!session.playing) return
    function sync(): void {
      if (audio.paused || audio.ended) return
      session.tick(audio.currentTime)
      frame = requestAnimationFrame(sync)
    }
    let frame = requestAnimationFrame(sync)
    return () => cancelAnimationFrame(frame)
  })

  /** Vrai quand le curseur est dans un champ : les raccourcis se taisent. */
  function typing(): boolean {
    const active = document.activeElement
    return Boolean(
      active &&
        (active.tagName === 'INPUT' ||
          active.tagName === 'TEXTAREA' ||
          active.tagName === 'SELECT' ||
          (active as HTMLElement).isContentEditable),
    )
  }

  async function onKey(event: KeyboardEvent): Promise<void> {
    if (
      typing() ||
      session.exportWarning ||
      session.problem ||
      session.job ||
      exportChoiceOpen ||
      exportAudioOpen ||
      exportVideoOpen ||
      session.screen === 'options'
    ) {
      if (event.key === 'Escape') {
        if (exportChoiceOpen) exportChoiceOpen = false
        else if (exportAudioOpen) exportAudioOpen = false
        // Pas de `exportVideoOpen = false` ici : l'écran de montage met son
        // travail à l'abri avant de se fermer, et il gère son propre Échap.
        // Fermer par-dessus lui sauterait cette mise à l'abri.
      }
      return
    }
    const control = event.ctrlKey || event.metaKey

    if (control && event.key.toLowerCase() === 'z') {
      event.preventDefault()
      await (event.shiftKey ? session.redo() : session.undo())
      return
    }
    if (control && event.key.toLowerCase() === 'y') {
      event.preventDefault()
      await session.redo()
      return
    }
    if (control) return

    switch (event.key) {
      case ' ':
        event.preventDefault()
        session.toggle()
        break
      case 'c':
        await session.edit({ op: 'split_here', moment: session.playhead })
        break
      case 'C':
        await session.edit({ op: 'split_track', moment: session.playhead })
        break
      case 'b':
      case 'B':
        session.toggleLoop()
        break
      case 'Delete':
        await session.edit({ op: 'delete_boundary', index: session.selected })
        break
      case 'ArrowLeft':
      case 'ArrowRight':
        event.preventDefault()
        session.seek(
          (await api.navigate(
            session.playhead,
            event.key === 'ArrowRight' ? 'next' : 'previous',
          )).moment,
        )
        break
      case 'Home':
        event.preventDefault()
        session.seek((await api.navigate(session.playhead, 'section')).moment)
        break
      case 'Escape':
        session.stop()
        break
    }
  }
</script>

<svelte:window onkeydown={onKey} />

<audio
  bind:this={audio}
  preload="none"
  ontimeupdate={() => session.tick(audio.currentTime)}
  onplay={() => (session.playing = true)}
  onpause={() => (session.playing = false)}
  onended={() => (session.playing = false)}
  onerror={() => {
    session.playing = false
    session.note(t('ui.the_recording_could_not_be_played'))
  }}
></audio>

<div class="app">
  {#if session.screen === 'options'}
    <Options onClose={() => (session.screen = session.open ? 'main' : 'empty')} />
  {:else if !session.open}
    <Empty />
  {:else}
    <Header
      onExport={() => (exportChoiceOpen = true)}
      onOptions={() => (session.screen = 'options')}
    />
    <Ribbon />
    <div class="panes">
      {#if session.analysed}
        <TrackList />
        <div class="detail">
          <!-- La carte d'édition remplit la hauteur disponible : c'est elle
               qu'on regarde, et le tracé gagne à être haut. -->
          <div class="card-slot">
            <EditCard />
          </div>
          <Transport />
        </div>
      {:else}
        <!-- Le concert est ouvert, l'analyse n'a pas tourné : la forme d'onde
             est déjà là et s'écoute, ce qui est tout l'intérêt de ne pas faire
             attendre l'extraction des descripteurs. -->
        <div class="detail">
          <div class="waiting">
            <p>{t('ui.the_waveform_is_ready_and_you_can_already')}</p>
            <button class="btn strong" onclick={() => session.analyze()}>{t('ui.analyze')}</button>
          </div>
          <Transport />
        </div>
      {/if}
    </div>
  {/if}

  {#if session.message}
    <div class="toast">{session.message}</div>
  {/if}

  {#if session.exportWarning && !session.problem}
    <div class="veil">
      <div class="alert" role="alertdialog" aria-label={t('ui.export_warning')}>
        <b>{t('ui.export_warning')}</b>
        <p>{session.exportWarning}</p>
        <div class="issues">
          <button class="btn" onclick={() => (session.exportWarning = '')}>{t('ui.close')}</button>
        </div>
      </div>
    </div>
  {/if}

  {#if session.problem}
    <div class="veil">
      <div class="alert" role="alertdialog">
        <b>{t('ui.something_went_wrong')}</b>
        <p>{session.problem}</p>
        <div class="issues">
          {#if session.missingSource?.project}
            <button
              class="btn accent"
              onclick={() => {
                const recovery = session.missingSource
                if (recovery) void session.relocate(recovery.project, recovery.missing)
              }}
            >{t('ui.choose_another_file')}</button>
          {/if}
          <button
            class="btn"
            onclick={() => {
              session.problem = ''
              session.missingSource = null
            }}>{t('ui.close')}</button
          >
        </div>
      </div>
    </div>
  {/if}
</div>

<UpdateBanner />

{#if session.job}
  <Busy job={session.job} />
{:else if extra}
  <Busy job={extra} />
{/if}

{#if exportChoiceOpen}
  <ExportChoiceModal
    onChooseAudio={() => {
      exportChoiceOpen = false
      exportAudioOpen = true
    }}
    onChooseVideo={() => {
      exportChoiceOpen = false
      exportVideoOpen = true
    }}
    onClose={() => (exportChoiceOpen = false)}
  />
{/if}

{#if exportAudioOpen}
  <ExportDialog
    onClose={() => (exportAudioOpen = false)}
    onBusy={(job) => (extra = job)}
  />
{/if}

{#if exportVideoOpen}
  <VideoMontageModal
    initialConfig={session.montageDraft?.config ?? session.state?.export.video_montage ?? null}
    initialDir={session.montageDraft?.dir ?? session.state?.export.dir ?? ''}
    onClose={() => (exportVideoOpen = false)}
    onSave={(config, dir) => (session.montageDraft = { config, dir })}
    onBusy={(job) => (extra = job)}
  />
{/if}

<style>
  .app {
    height: 100vh;
    display: flex;
    flex-direction: column;
    min-height: 0;
  }

  .panes {
    flex: 1;
    display: flex;
    min-height: 0;
  }

  .detail {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-width: 0;
    min-height: 0;
  }

  .card-slot {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
  }

  .waiting {
    flex: 1;
    display: grid;
    place-content: center;
    justify-items: center;
    gap: 18px;
    padding: 40px;
    text-align: center;
  }

  .waiting p {
    max-width: 46ch;
    margin: 0;
    color: var(--ink-2);
    line-height: 1.6;
  }

  /* La bulle est passée du bas à la barre du haut, à hauteur des menus.

     En bas, elle se posait à quelques pixels au-dessus du transport, c'est-à-
     dire sur la rangée d'outils de la carte : les champs de frontière et les
     boutons de coupe disparaissaient sous le message au moment même où l'on
     venait de s'en servir. Ici, elle occupe le vide laissé entre le nom du
     concert et les boutons — la seule bande de la fenêtre qui ne porte rien.

     Sur une fenêtre étroite, un message long peut mordre sur les boutons ;
     `pointer-events: none` fait que le clic les atteint quand même, et le
     message s'efface au bout de quatre secondes. */
  .toast {
    position: fixed;
    left: 50%;
    top: 30px;
    transform: translate(-50%, -50%);
    background: var(--ink);
    color: var(--on-ink);
    font-size: 12.5px;
    padding: 9px 16px;
    border-radius: 20px;
    box-shadow: var(--shadow-float);
    z-index: 20;
    pointer-events: none;
    max-width: min(520px, 44vw);
    /* Un chemin d'export passe à la ligne plutôt que d'être coupé : la bulle
       ne se survole pas, donc ce qui n'y tient pas est perdu. */
    overflow-wrap: anywhere;
    text-align: center;
    line-height: 1.45;
  }

  .veil {
    position: fixed;
    inset: 0;
    background: var(--veil);
    display: grid;
    place-items: center;
    z-index: 50;
  }

  .alert {
    width: min(460px, 90vw);
    background: var(--surface);
    border-radius: var(--radius-card);
    box-shadow: var(--shadow-float);
    padding: 22px 24px;
  }

  .alert p {
    margin: 10px 0 18px;
    color: var(--ink-2);
    font-size: 13px;
    line-height: 1.55;
    white-space: pre-wrap;
  }

  .issues {
    display: flex;
    gap: 8px;
    justify-content: flex-end;
  }
</style>

<script lang="ts">
  import { devicePixelRatio } from 'svelte/reactivity/window'
  import { session } from '../lib/session.svelte'
  import { drawPlayhead } from '../lib/wave'

  let { start, span, detailed = false }: {
    start: number
    span: number
    detailed?: boolean
  } = $props()

  const share = $derived(span > 0 ? (session.playhead - start) / span : -1)
  let strip = $state<HTMLCanvasElement>()
  let pixels = $state(0)
  const ratio = $derived(devicePixelRatio.current ?? 1)

  $effect(() => {
    if (!strip) return
    // À 125 % par exemple, arrondir la largeur CSS avant de la multiplier
    // peut dédoubler ou supprimer une colonne au milieu de la piste.
    const scale = ratio
    const observer = new ResizeObserver(([entry]) => {
      pixels = entry.devicePixelContentBoxSize?.[0]?.inlineSize ?? Math.round(entry.contentRect.width * scale)
    })
    observer.observe(strip)
    return () => observer.disconnect()
  })

  $effect(() => {
    if (!strip || !pixels) return
    void session.theme
    if (strip.width !== pixels) strip.width = pixels
    drawPlayhead(strip, share, ratio)
  })
</script>

<!-- Seul le curseur bouge pendant la lecture. Le canvas de l'onde reste intact. -->
{#if share >= 0 && share <= 1}
  {#if detailed}
    <canvas class="strip" bind:this={strip} height="1" aria-hidden="true"></canvas>
  {/if}
  <div class="playhead" aria-hidden="true" style:transform="translateX({share * 100}%)">
    <span class={detailed ? 'tip' : 'line'}></span>
  </div>
{/if}

<style>
  .playhead, .strip {
    position: absolute;
    inset: 0;
    pointer-events: none;
  }

  .strip {
    width: 100%;
    height: 100%;
    image-rendering: pixelated;
  }

  .line {
    display: block;
    width: 2px;
    height: 100%;
    margin-left: -1px;
    background: var(--cursor);
    box-shadow: 0 0 0 1px var(--cursor-halo);
  }

  .tip {
    display: block;
    margin-left: -4px;
    width: 8px;
    height: 6px;
    background: var(--cursor);
    clip-path: polygon(0 0, 100% 0, 50% 100%);
  }
</style>

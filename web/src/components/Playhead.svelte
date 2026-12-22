<script lang="ts">
  import { session } from '../lib/session.svelte'

  let { start, span, detailed = false }: {
    start: number
    span: number
    detailed?: boolean
  } = $props()

  const share = $derived(span > 0 ? (session.playhead - start) / span : -1)
</script>

<!-- Seul le curseur bouge pendant la lecture. Le canvas de l'onde reste intact. -->
{#if share >= 0 && share <= 1}
  <div class="playhead" aria-hidden="true" style:transform="translateX({share * 100}%)">
    <span class:detailed></span>
  </div>
{/if}

<style>
  .playhead {
    position: absolute;
    inset: 0;
    pointer-events: none;
  }

  span {
    display: block;
    width: 2px;
    height: 100%;
    margin-left: -1px;
    background: var(--cursor);
    box-shadow: 0 0 0 1px var(--cursor-halo);
  }

  .detailed::before {
    content: '';
    display: block;
    margin-left: -3px;
    width: 8px;
    height: 6px;
    background: var(--cursor);
    clip-path: polygon(0 0, 100% 0, 50% 100%);
  }
</style>

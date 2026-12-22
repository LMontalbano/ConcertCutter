<script lang="ts">
  import type { Comparison, DetectionMethod } from '../lib/api'
  import { tenths } from '../lib/format'
  import { t } from '../lib/i18n.svelte'
  import { session } from '../lib/session.svelte'

  let { comparison }: { comparison: Comparison } = $props()
  const methods: DetectionMethod[] = ['classic', 'preview']
  const count = $derived(comparison.differences.length)
</script>

<section aria-label={t('detection.compare')}>
  <div class="summary">
    {#each methods as method (method)}
      {@const result = comparison[method]}
      {@const preview = method === 'preview'}
      <button
        class="version"
        aria-pressed={comparison.active === method}
        disabled={session.switching}
        title={preview ? t('detection.preview_hint') : t('detection.classic_hint')}
        onclick={() => session.selectDetection(method)}
      >
        <strong>
          {preview ? t('detection.preview') : t('detection.classic')}
          {#if preview}<span class="preview">{t('detection.badge')}</span>{/if}
          {#if comparison.active === method}<span class="check" aria-hidden="true">✓</span>{/if}
        </strong>
        <span>{t('count.tracks', { count: result.tracks })}</span>
        <span class="removed">
          {result.gaps} {t('ui.to_remove')} · <span class="mono">{tenths(result.removed)}</span>
        </span>
      </button>
    {/each}
  </div>
  <div class="navigation">
    {#if count}
      <span>{t('detection.differences', { count })}</span>
      <button disabled={session.switching} onclick={() => session.nextDifference()}>
        {t('detection.next')} <span aria-hidden="true">→</span>
      </button>
    {:else}
      <span>{t('detection.same')}</span>
    {/if}
  </div>
  <div class="export-note">{t('detection.export')}</div>
</section>

<style>
  section {
    padding: 12px 16px 10px;
    border-bottom: 1px solid var(--border);
    color: var(--ink-2);
    font-size: 12px;
  }
  .summary {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
  }
  .version {
    display: grid;
    gap: 2px;
    padding: 8px 10px;
    text-align: left;
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }
  .version:hover { background: var(--hover); }
  .version[aria-pressed='true'] {
    border-color: var(--accent);
    background: var(--accent-soft);
  }
  strong, .navigation {
    display: flex;
    align-items: center;
    gap: 6px;
  }
  strong {
    color: var(--ink);
    font-size: 13px;
  }
  .preview {
    font-size: 10px;
    padding: 1px 5px;
    background: var(--ink);
    color: var(--on-ink);
    border-radius: var(--radius-sm);
  }
  .check { margin-left: auto; color: var(--accent); }
  .removed { color: var(--gap); }
  .mono { font-size: 11px; }
  .navigation {
    justify-content: space-between;
    margin-top: 6px;
    min-height: 24px;
  }
  .navigation button {
    color: var(--accent);
    font-weight: 600;
    padding: 4px 0 4px 8px;
  }
  .navigation button:hover { text-decoration: underline; }
  .export-note { font-size: 11.5px; }
</style>

<script lang="ts">
  import { HEIGHT, WIDTH, linePath, plotted, rangeText, strengthCharts } from "../lib/charts";
  import type { GenerationRow } from "../lib/types";

  interface Props {
    /** The generations of one size. */
    rows: GenerationRow[];
  }

  let { rows }: Props = $props();
  const charts = $derived(strengthCharts(rows));
</script>

<div class="charts">
  {#each charts as chart (chart.key)}
    <figure>
      <figcaption>{chart.title}</figcaption>
      {#if chart.points.length}
        <svg viewBox={`0 0 ${WIDTH} ${HEIGHT}`} role="img" aria-label={chart.title}>
          <path d={linePath(chart)} fill="none" stroke="currentColor" stroke-width="1.5" />
          {#each plotted(chart) as point (point.generation)}
            <circle cx={point.x} cy={point.y} r="2.5" fill="currentColor">
              <title>generation {point.generation}: {chart.format(point.value)}</title>
            </circle>
          {/each}
        </svg>
        <p class="muted">{rangeText(chart)}</p>
      {:else}
        <p class="muted">no data yet</p>
      {/if}
      <p class="muted">{chart.explanation}</p>
    </figure>
  {/each}
</div>

<style>
  .charts {
    display: flex;
    flex-wrap: wrap;
    gap: 1rem;
  }
  figure {
    margin: 0;
    max-width: 16rem;
  }
  figcaption {
    font-weight: bold;
  }
  svg {
    width: 100%;
    height: auto;
  }
</style>

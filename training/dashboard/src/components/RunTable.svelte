<script lang="ts">
  import { canStop, duration, progress, relaunches, stage, usd } from "../lib/format";
  import type { Run } from "../lib/types";

  interface Props {
    runs: Run[];
    selected: string | null;
    onselect: (runId: string) => void;
    onstop: (runId: string) => void;
  }

  let { runs, selected, onselect, onstop }: Props = $props();
  // a stop is asked for once and done on the second click
  let confirming = $state<string | null>(null);

  function stopClicked(event: MouseEvent, runId: string) {
    event.stopPropagation();
    if (confirming === runId) {
      confirming = null;
      onstop(runId);
    } else {
      confirming = runId;
    }
  }

  // Enter or Space on a focused row selects it, as a click does; not on the stop button in it
  function rowKey(event: KeyboardEvent, runId: string) {
    if (event.target !== event.currentTarget) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      onselect(runId);
    }
  }
</script>

{#if runs.length === 0}
  <p class="muted">No run in the ledger or in runs/ yet.</p>
{:else}
  <table>
    <thead>
      <tr>
        <th>size</th>
        <th>kind</th>
        <th>outcome</th>
        <th>stage</th>
        <th>progress</th>
        <th>elapsed</th>
        <th>cost</th>
        <th>relaunches</th>
        <th>run</th>
        <th></th>
      </tr>
    </thead>
    <tbody>
      {#each runs as run (run.run_id)}
        <tr
          class:selected={selected === run.run_id}
          tabindex="0"
          aria-selected={selected === run.run_id}
          onclick={() => onselect(run.run_id)}
          onkeydown={(event) => rowKey(event, run.run_id)}
        >
          <td>{run.size ?? "?"}</td>
          <td>{run.kind}</td>
          <td class={`outcome-${run.outcome}`}>{run.outcome}</td>
          <td>{stage(run)}</td>
          <td>{progress(run.progress)}</td>
          <td>{duration(run.elapsed_seconds)}</td>
          <td>{usd(run.cost_usd)}</td>
          <td>{relaunches(run)}</td>
          <td class="muted">{run.run_id}</td>
          <td>
            {#if canStop(run)}
              <button class="danger" onclick={(event) => stopClicked(event, run.run_id)}>
                {confirming === run.run_id ? "confirm stop" : "stop"}
              </button>
            {:else if run.running && run.stop_requested_at}
              <span class="muted">stopping</span>
            {/if}
          </td>
        </tr>
      {/each}
    </tbody>
  </table>
{/if}

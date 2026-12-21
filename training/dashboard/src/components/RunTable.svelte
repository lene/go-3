<script lang="ts">
  import {
    ALL_CHAINS,
    NO_MATCH,
    archivedHint,
    outcomeChoices,
    visibleChains,
  } from "../lib/chainfilter";
  import type { ChainFilter } from "../lib/chainfilter";
  import { attemptText, chains, earlierAttemptText, hidingChain } from "../lib/chains";
  import {
    canStop,
    duration,
    outcomeClass,
    progress,
    runLabel,
    runTooltip,
    stage,
    usd,
  } from "../lib/format";
  import type { Chain } from "../lib/chains";
  import type { Run } from "../lib/types";

  interface Props {
    runs: Run[];
    /** The training sizes of the defaults, the size filter's choices; none until they come. */
    sizes: number[];
    selected: string | null;
    onselect: (runId: string) => void;
    onstop: (runId: string) => void;
  }

  let { runs, sizes, selected, onselect, onstop }: Props = $props();
  const grouped = $derived(chains(runs));
  // the size and outcome filter stays across the polls, until the page is reloaded
  let filter = $state<ChainFilter>({ ...ALL_CHAINS });
  const shelved = $derived(visibleChains(grouped, selected, filter));
  const hint = $derived(archivedHint(shelved, filter));
  // the archived chains stay folded or open across the polls; folded at first
  let archivedOpen = $state(false);
  // a stop is asked for once and done on the second click
  let confirming = $state<string | null>(null);
  // the chains whose earlier runs show, by their first run, which a relaunch does not change
  let expanded = $state<Record<string, boolean>>({});
  // the selected run whose chain was last expanded to show it: the operator may fold it again
  let revealed: string | null = null;

  // a relaunch hides the selected run under the chain's new latest run: its chain expands
  $effect(() => {
    const hiding = hidingChain(grouped, selected);
    if (hiding && revealed !== selected) {
      expanded[hiding.key] = true;
      revealed = selected;
    } else if (!hiding) {
      revealed = null;
    }
  });

  function stopClicked(event: MouseEvent, runId: string) {
    event.stopPropagation();
    if (confirming === runId) {
      confirming = null;
      onstop(runId);
    } else {
      confirming = runId;
    }
  }

  function toggle(event: MouseEvent, key: string) {
    event.stopPropagation();
    expanded[key] = !expanded[key];
  }

  // Enter or Space on a focused row selects it, as a click does; not on a button in it
  function rowKey(event: KeyboardEvent, runId: string) {
    if (event.target !== event.currentTarget) return;
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      onselect(runId);
    }
  }
</script>

{#snippet row(run: Run, attempt: string, chain: Chain | null)}
  <tr
    class:selected={selected === run.run_id}
    class:earlier={chain === null}
    tabindex="0"
    aria-selected={selected === run.run_id}
    title={runTooltip(run, new Date())}
    onclick={() => onselect(run.run_id)}
    onkeydown={(event) => rowKey(event, run.run_id)}
  >
    <td class="run-label">{runLabel(run)}</td>
    <td>{run.kind}</td>
    <td class={outcomeClass(run.outcome)}>{run.outcome}</td>
    <td class="wrap">{stage(run)}</td>
    <td>{progress(run.progress)}</td>
    <td>{duration(run.elapsed_seconds)}</td>
    <td>{usd(run.cost_usd)}</td>
    <td>
      {attempt}
      {#if chain?.earlier.length}
        <button
          class="link"
          aria-expanded={Boolean(expanded[chain.key])}
          title="the earlier runs of this relaunch chain"
          onclick={(event) => toggle(event, chain.key)}
        >
          {expanded[chain.key] ? "▾" : "▸"} {chain.earlier.length} earlier
        </button>
      {/if}
    </td>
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
{/snippet}

{#snippet chainRows(list: Chain[])}
  {#each list as chain (chain.key)}
    {@render row(chain.latest, attemptText(chain), chain)}
    {#if expanded[chain.key]}
      {#each chain.earlier as run, index (run.run_id)}
        {@render row(run, earlierAttemptText(chain, index), null)}
      {/each}
    {/if}
  {/each}
{/snippet}

{#if runs.length === 0}
  <p class="muted">No run in the ledger or in runs/ yet.</p>
{:else}
  <div class="list-controls">
    <label>
      size
      <select bind:value={filter.size}>
        <option value={null}>all</option>
        {#each sizes as option (option)}
          <option value={option}>{option}</option>
        {/each}
      </select>
    </label>
    <label>
      outcome
      <select bind:value={filter.outcome}>
        <option value={null}>all</option>
        {#each outcomeChoices(grouped, filter.outcome) as option (option)}
          <option value={option}>{option}</option>
        {/each}
      </select>
    </label>
  </div>
  {#if shelved.shown.length === 0 && shelved.archived.length === 0}
    <p class="muted">{NO_MATCH}</p>
  {:else}
    {#if hint}<p class="muted">{hint}</p>{/if}
    <!-- one table, so that the archived rows line up with the shown ones -->
    <table class="runs">
      <thead>
        <tr>
          <th>run</th>
          <th>kind</th>
          <th>outcome</th>
          <th>stage</th>
          <th>progress</th>
          <th>elapsed</th>
          <th>cost</th>
          <th>attempt</th>
          <th></th>
        </tr>
      </thead>
      <tbody>
        {@render chainRows(shelved.shown)}
      </tbody>
      {#if shelved.archived.length}
        <tbody class="archived">
          <tr class="archive-toggle">
            <td colspan="9">
              <button
                class="link"
                aria-expanded={archivedOpen}
                title="the older chains of each kind and size"
                onclick={() => (archivedOpen = !archivedOpen)}
              >
                {archivedOpen ? "▾" : "▸"} archived ({shelved.archived.length})
              </button>
            </td>
          </tr>
          {#if archivedOpen}
            {@render chainRows(shelved.archived)}
          {/if}
        </tbody>
      {/if}
    </table>
  {/if}
{/if}

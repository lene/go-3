<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import { duration, relaunchCountProblem, relaunchStatus, time, usd } from "../lib/format";
  import type { RunDetail } from "../lib/types";

  const POLL_MS = 30_000;

  interface Props {
    api: Api;
    runId: string;
    maxRelaunches: number;
    onchanged: () => void;
  }

  let { api, runId, maxRelaunches, onchanged }: Props = $props();
  let detail = $state<RunDetail | null>(null);
  let error = $state<string | null>(null);
  let count = $state(0);
  let countError = $state<string | null>(null);
  // the run whose count the input has: a poll must not reset a count being edited
  let countOf: string | null = null;

  async function load(id: string) {
    try {
      const loaded = await api.run(id);
      // a response for a run no longer selected is dropped
      if (id !== runId) return;
      detail = loaded;
      if (countOf !== id) {
        count = loaded.run.relaunch?.allowed ?? 0;
        countOf = id;
      }
      error = null;
    } catch (failure) {
      if (id === runId) error = errorText(failure);
    }
  }

  async function setCount() {
    countError = relaunchCountProblem(count, maxRelaunches);
    if (countError) return;
    try {
      await api.setRelaunches(runId, count);
      countError = null;
      onchanged();
      load(runId);
    } catch (failure) {
      countError = errorText(failure);
    }
  }

  $effect(() => {
    const id = runId;
    detail = null;
    load(id);
    const timer = setInterval(() => load(id), POLL_MS);
    return () => clearInterval(timer);
  });
</script>

<section>
  <h2>Run {runId}</h2>
  {#if error}<p class="error">{error}</p>{/if}
  {#if detail}
    {@const run = detail.run}
    <table>
      <tbody>
        <tr><th>outcome</th><td class={`outcome-${run.outcome}`}>{run.outcome}</td></tr>
        {#if run.end_line}<tr><th>last line</th><td class="wrap">{run.end_line}</td></tr>{/if}
        {#if run.match_result}<tr><th>match</th><td>{run.match_result}</td></tr>{/if}
        <tr><th>started</th><td>{time(run.started)}</td></tr>
        <tr><th>elapsed</th><td>{duration(run.elapsed_seconds)}</td></tr>
        {#if run.kind === "cloud"}
          <tr>
            <th>host</th>
            <td>
              {run.instance_type} in {run.zone ?? run.region}{run.instance_id
                ? `, ${run.instance_id}`
                : ""}
              {run.host_state ? `(${run.host_state})` : ""}
            </td>
          </tr>
          <tr><th>commit</th><td>{run.commit}</td></tr>
          <tr><th>deadline</th><td>{time(run.deadline)} ({run.hours} h)</td></tr>
          <tr><th>cost so far</th><td>{usd(run.cost_usd)} of {usd(run.reserved_usd)} reserved</td></tr>
        {:else}
          <tr><th>process</th><td>{run.pid ?? "?"}</td></tr>
        {/if}
        <tr><th>loop arguments</th><td>{run.loop_args.join(" ")}</td></tr>
        {#if run.stop_requested_at}
          <tr><th>stop requested</th><td>{time(run.stop_requested_at)}</td></tr>
        {/if}
      </tbody>
    </table>
    {#if run.stop_note}<p class="note">{run.stop_note}</p>{/if}
    {#if run.relaunch}
      <p>
        <label>
          relaunches after a spot reclaim
          <input class="number" type="number" min="0" max={maxRelaunches} step="1" bind:value={count} />
        </label>
        <button onclick={setCount}>set</button>
        <span class="muted">used {run.relaunch.used}</span>
        {#if run.relaunch.parent}<span class="muted">, relaunch of {run.relaunch.parent}</span>{/if}
      </p>
      {#if countError}<p class="error">{countError}</p>{/if}
      {#if relaunchStatus(run.relaunch)}<p class="note">{relaunchStatus(run.relaunch)}</p>{/if}
    {/if}
    {#if detail.matches.length}
      <h2>Matches</h2>
      <table>
        <thead>
          <tr><th>generation</th><th>attempt</th><th>wins</th><th>promoted</th><th>finished</th></tr>
        </thead>
        <tbody>
          {#each detail.matches as match (match.finished)}
            <tr>
              <td>{match.generation}</td>
              <td>{match.attempt}</td>
              <td>{match.candidate_wins} of {match.games}</td>
              <td>{match.promoted ? "yes" : "no"}</td>
              <td>{time(match.finished)}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
    <h2>Log, last {detail.log.length} lines</h2>
    {#if detail.log.length}
      <pre>{detail.log.join("\n")}</pre>
    {:else}
      <p class="muted">booting: no log uploaded yet</p>
    {/if}
  {:else if !error}
    <p class="muted">loading…</p>
  {/if}
</section>

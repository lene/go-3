<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import {
    POLL_MS,
    POLL_SECONDS,
    duration,
    hostLine,
    outcomeClass,
    plural,
    relaunchCountProblem,
    relaunchStatus,
    time,
    usd,
  } from "../lib/format";
  import {
    DEFAULT_FILTER,
    LINE_KINDS,
    LOG_ROWS,
    filterLog,
    follows,
    kindCounts,
    localTime,
    logBoxHeight,
    parseLog,
    scrollAfterRender,
    showsAll,
    toggleAll,
  } from "../lib/logview";
  import type { LogFilter } from "../lib/logview";
  import type { RunDetail } from "../lib/types";
  import Help from "./Help.svelte";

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
  // the panel's parts stay open or closed across the polls and the runs selected
  let detailsOpen = $state(true);
  let logOpen = $state(true);
  let filter = $state<LogFilter>({ ...DEFAULT_FILTER });
  let search = $state("");
  let logBox = $state<HTMLDivElement | null>(null);
  // whether the log box follows its latest entry: until the operator scrolls up
  let following = true;

  const entries = $derived(parseLog(detail?.log ?? []));
  const shown = $derived(filterLog(entries, filter, search));
  const counts = $derived(kindCounts(entries));

  function logScrolled() {
    if (logBox) following = follows({ kind: "scrolled", ...scrollOf(logBox) });
  }

  function scrollOf(box: HTMLElement) {
    return {
      scrollTop: box.scrollTop,
      clientHeight: box.clientHeight,
      scrollHeight: box.scrollHeight,
    };
  }

  // after a poll, a filter or opening the log: the box is as high as its last LOG_ROWS entries,
  // set through the CSSOM, which the page's CSP allows, and shows the latest entry unless
  // scrolled up; `following` is no state, so that a scroll does not run this again
  $effect(() => {
    if (!shown || !logOpen || !logBox) return;
    const rows = [...logBox.querySelectorAll("tbody tr")].map(
      (row) => row.getBoundingClientRect().height,
    );
    const header = logBox.querySelector("thead")?.getBoundingClientRect().height ?? 0;
    const height = logBoxHeight(rows, header);
    logBox.style.maxHeight = height === null ? "" : `${height}px`;
    logBox.scrollTop = scrollAfterRender(following, scrollOf(logBox));
  });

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
    following = follows({ kind: "selected" });
    load(id);
    const timer = setInterval(() => load(id), POLL_MS);
    return () => clearInterval(timer);
  });
</script>

<section>
  <details class="fold" bind:open={detailsOpen}>
    <summary><h2>Run {runId}</h2></summary>
    <Help panel="the run details">
      <p>
        The selected run: its outcome, host, commit, deadline and cost so far, the promotion
        matches of its size that it played, and its log below. A run launched with relaunches has
        an Auto Scaling group: after a spot reclaim AWS starts its next host as soon as there is
        one, and all its hosts write to one log. The relaunch count of a run from before 0.8.7
        can be changed, but not below what its chain has used. The panel refreshes every {POLL_SECONDS} s.
      </p>
    </Help>
    {#if error}<p class="error">{error}</p>{/if}
    {#if detail}
      {@const run = detail.run}
      <table>
        <tbody>
          <tr><th>outcome</th><td class={outcomeClass(run.outcome)}>{run.outcome}</td></tr>
          {#if run.end_line}<tr><th>last line</th><td class="wrap">{run.end_line}</td></tr>{/if}
          {#if run.match_result}<tr><th>match</th><td>{run.match_result}</td></tr>{/if}
          <tr><th>started</th><td>{time(run.started)}</td></tr>
          <tr><th>elapsed</th><td>{duration(run.elapsed_seconds)}</td></tr>
          {#if run.kind === "cloud"}
            <tr>
              <th>host</th>
              <td>{hostLine(run)}</td>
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
      {#if run.relaunch && run.group}
        <p>
          relaunches after a spot reclaim: {run.relaunch.used} of {run.relaunch.allowed} used
          <span class="muted">, fixed at the launch: AWS starts the next host</span>
        </p>
      {:else if run.relaunch}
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
    {:else if !error}
      <p class="muted">loading…</p>
    {/if}
  </details>
  <details class="fold" bind:open={logOpen}>
    <summary>
      <h2>Log</h2>
      {#if detail}
        <span class="muted">{shown.length} of {plural(entries.length, "line")}, latest last</span>
      {/if}
    </summary>
    <Help panel="the log">
      <p>
        The last lines of the run's log, in your local time. Host lines come from the cloud
        host's bootstrap, loop lines from the promotion loop and its steps (with the GPU load
        since the line before), raw lines are the untimed output of the setup and the steps; an
        untimed line has the time of the line before it, or the first time after it at the start
        of the log, shown dimmed.
      </p>
      <p>
        The box shows about {LOG_ROWS} lines and keeps to the latest one after each refresh,
        unless you scroll up. The kinds and the search narrow the lines down; "all" shows every
        kind, and clicked again the default, loop and host lines.
      </p>
    </Help>
    {#if error}<p class="error">{error}</p>{/if}
    {#if detail && entries.length}
      <div class="log-filters">
        <label>
          <input type="checkbox" checked={showsAll(filter)} onchange={() => (filter = toggleAll(filter))} />
          all
        </label>
        {#each LINE_KINDS as kind (kind)}
          <label>
            <input type="checkbox" bind:checked={filter[kind]} />
            {kind} <span class="muted">{counts[kind]}</span>
          </label>
        {/each}
        <input class="log-search" type="search" placeholder="search the log" bind:value={search} />
      </div>
      <div class="log-box" bind:this={logBox} onscroll={logScrolled}>
        {#if shown.length}
          <table class="log">
            <thead>
              <tr><th>local time</th><th>GPU</th><th>line</th></tr>
            </thead>
            <tbody>
              {#each shown as entry (entry.index)}
                <tr class={`log-${entry.kind}`}>
                  <td class="log-time" class:muted={entry.carried} title={entry.time ?? ""}>
                    {localTime(entry.time)}
                  </td>
                  <td class="log-gpu">{entry.gpu ?? ""}</td>
                  <td class="log-text">{entry.text}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        {:else}
          <p class="muted">no line of the kinds shown{search.trim() ? " has the search text" : ""}</p>
        {/if}
      </div>
    {:else if detail}
      <p class="muted">booting: no log uploaded yet</p>
    {:else if !error}
      <p class="muted">loading…</p>
    {/if}
  </details>
</section>

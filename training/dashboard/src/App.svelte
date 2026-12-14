<script lang="ts">
  import { onMount } from "svelte";
  import { Api, errorText } from "./lib/api";
  import { MAX_RELAUNCHES, isActive } from "./lib/format";
  import type { Defaults, Job, Month, RunsView } from "./lib/types";
  import JobList from "./components/JobList.svelte";
  import LaunchPanel from "./components/LaunchPanel.svelte";
  import LocalPanel from "./components/LocalPanel.svelte";
  import MonthPanel from "./components/MonthPanel.svelte";
  import PricesPanel from "./components/PricesPanel.svelte";
  import RunDetailPanel from "./components/RunDetailPanel.svelte";
  import RunTable from "./components/RunTable.svelte";

  // the page polls the API this often; the API reads the bucket at most every 30 s
  const POLL_MS = 30_000;
  // and the jobs this often while one is queued or running
  const JOB_POLL_MS = 5_000;

  const api = new Api();
  let view = $state<RunsView | null>(null);
  let month = $state<Month | null>(null);
  let jobs = $state<Job[]>([]);
  let defaults = $state<Defaults | null>(null);
  let errors = $state<Record<string, string | null>>({});
  let selected = $state<string | null>(null);

  async function load<T>(name: string, call: () => Promise<T>, done: (value: T) => void) {
    try {
      done(await call());
      errors[name] = null;
    } catch (error) {
      errors[name] = errorText(error);
    }
  }

  function refreshRuns() {
    return load("runs", () => api.runs(), (value) => (view = value));
  }

  function refreshJobs() {
    return load("jobs", () => api.jobs(), (value) => (jobs = value.jobs));
  }

  function refresh() {
    refreshRuns();
    refreshJobs();
    load("month", () => api.month(), (value) => (month = value));
  }

  async function stop(runId: string) {
    await load("stop", () => api.stop(runId), () => undefined);
    refreshRuns();
  }

  onMount(() => {
    refresh();
    load("defaults", () => api.defaults(), (value) => (defaults = value));
    const timer = setInterval(refresh, POLL_MS);
    const jobTimer = setInterval(() => {
      if (jobs.some(isActive)) refreshJobs();
    }, JOB_POLL_MS);
    return () => {
      clearInterval(timer);
      clearInterval(jobTimer);
    };
  });
</script>

<main>
  <h1>Training dashboard</h1>
  <p class="note">
    {view?.note ?? "auto-relaunch works only while the dashboard runs"}; the page refreshes
    every 30 s.
  </p>

  <section>
    <h2>Runs</h2>
    {#if errors.runs}<p class="error">{errors.runs}</p>{/if}
    {#if errors.stop}<p class="error">stop: {errors.stop}</p>{/if}
    {#if view}
      <RunTable runs={view.runs} {selected} onselect={(id) => (selected = id)} onstop={stop} />
    {:else if !errors.runs}
      <p class="muted">loading…</p>
    {/if}
  </section>

  {#if selected}
    <RunDetailPanel
      {api}
      runId={selected}
      maxRelaunches={defaults?.max_relaunches ?? MAX_RELAUNCHES}
      onchanged={refreshRuns}
    />
  {/if}

  <JobList {jobs} error={errors.jobs ?? null} />

  <div class="row">
    <LaunchPanel {api} {defaults} onqueued={refreshJobs} />
    <LocalPanel {api} {defaults} onstarted={refreshRuns} />
  </div>

  <div class="row">
    <PricesPanel {api} />
    <MonthPanel {month} error={errors.month ?? null} />
  </div>
</main>

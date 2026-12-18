<script lang="ts">
  import { onMount } from "svelte";
  import { Api, errorText } from "./lib/api";
  import { NO_DEFAULTS, loadDefaults } from "./lib/defaults";
  import { generationZeroEnded } from "./lib/evaluation";
  import { MAX_RELAUNCHES, isActive } from "./lib/format";
  import type {
    Defaults,
    GenerationsView,
    Job,
    JobsView,
    Month,
    RunsView,
    TestsView,
  } from "./lib/types";
  import GenerationsPanel from "./components/GenerationsPanel.svelte";
  import JobList from "./components/JobList.svelte";
  import LaunchPanel from "./components/LaunchPanel.svelte";
  import LocalPanel from "./components/LocalPanel.svelte";
  import MonthPanel from "./components/MonthPanel.svelte";
  import PricesPanel from "./components/PricesPanel.svelte";
  import RunDetailPanel from "./components/RunDetailPanel.svelte";
  import RunTable from "./components/RunTable.svelte";
  import TestJobList from "./components/TestJobList.svelte";
  import TestMatchPanel from "./components/TestMatchPanel.svelte";

  // the page polls the API this often; the API reads the bucket at most every 30 s
  const POLL_MS = 30_000;
  // and the jobs this often while one is queued or running
  const JOB_POLL_MS = 5_000;

  const api = new Api();
  let view = $state<RunsView | null>(null);
  let month = $state<Month | null>(null);
  let jobs = $state<Job[]>([]);
  let queueError = $state<string | null>(null);
  let defaultsState = $state(NO_DEFAULTS);
  const defaults = $derived<Defaults | null>(defaultsState.defaults);
  const defaultsError = $derived(defaultsState.error);
  let generations = $state<GenerationsView | null>(null);
  let tests = $state<TestsView | null>(null);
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
    // a cancel's error stays until the jobs are next refreshed
    return load("jobs", () => api.jobs(), (value) => {
      showJobs(value);
      errors.cancel = null;
    });
  }

  function refreshGenerations() {
    return load("generations", () => api.generations(), (value) => (generations = value));
  }

  function refreshTests() {
    return load("tests", () => api.tests(), (value) => (tests = value));
  }

  // the sizes are in the defaults only: asked again on each refresh until they have come
  async function refreshDefaults() {
    defaultsState = await loadDefaults(defaultsState, () => api.defaults());
  }

  function refresh() {
    refreshDefaults();
    refreshRuns();
    refreshJobs();
    refreshGenerations();
    refreshTests();
    refreshMonth();
  }

  function refreshMonth() {
    return load("month", () => api.month(), (value) => (month = value));
  }

  async function stopTest(jobId: string) {
    await load("tests", () => api.stopTest(jobId), () => undefined);
    refreshTests();
  }

  function showJobs(value: JobsView) {
    // a generation 0 that a job has just published shows in its size's panel
    if (generationZeroEnded(jobs, value.jobs)) refreshGenerations();
    jobs = value.jobs;
    queueError = value.queue_error;
  }

  async function cancelQueued(queueId: string) {
    await load("cancel", () => api.cancelQueued(queueId), () => undefined);
    await load("jobs", () => api.jobs(), showJobs);
  }

  async function stop(runId: string) {
    await load("stop", () => api.stop(runId), () => undefined);
    refreshRuns();
  }

  onMount(() => {
    refresh();
    const timer = setInterval(refresh, POLL_MS);
    const jobTimer = setInterval(() => {
      if (jobs.some(isActive)) refreshJobs();
      if (tests?.jobs.some(isActive)) {
        refreshTests();
        // a test match that has just ended shows in its generation's row and rating
        refreshGenerations();
      }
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
    {view?.note ?? "auto-relaunch and queued launches work only while a dashboard runs"};
    the page refreshes every 30 s.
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

  <JobList
    {jobs}
    error={errors.jobs ?? null}
    {queueError}
    cancelError={errors.cancel ?? null}
    oncancel={cancelQueued}
  />

  <div class="row">
    <LaunchPanel {api} {defaults} {defaultsError} onqueued={refreshJobs} />
    <LocalPanel {api} {defaults} {defaultsError} onstarted={refreshRuns} />
  </div>

  <GenerationsPanel
    {api}
    view={generations}
    error={errors.generations ?? null}
    {jobs}
    onqueued={refreshJobs}
  />

  <TestMatchPanel {api} {defaults} {defaultsError} {generations} onstarted={refreshTests} />

  <TestJobList view={tests} error={errors.tests ?? null} onstop={stopTest} />

  <div class="row">
    <PricesPanel {api} />
    <MonthPanel {api} {month} error={errors.month ?? null} onsaved={(saved) => (month = saved)} />
  </div>
</main>

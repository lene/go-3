<script lang="ts">
  import { onMount } from "svelte";
  import { Api, errorText } from "./lib/api";
  import { NO_DEFAULTS, loadDefaults } from "./lib/defaults";
  import { generationZeroEnded } from "./lib/evaluation";
  import { MAX_RELAUNCHES, POLL_MS, POLL_SECONDS, isActive, plural } from "./lib/format";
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
  import Help from "./components/Help.svelte";
  import JobList from "./components/JobList.svelte";
  import LaunchPanel from "./components/LaunchPanel.svelte";
  import LocalPanel from "./components/LocalPanel.svelte";
  import MonthPanel from "./components/MonthPanel.svelte";
  import PricesPanel from "./components/PricesPanel.svelte";
  import RunDetailPanel from "./components/RunDetailPanel.svelte";
  import RunTable from "./components/RunTable.svelte";
  import TestJobList from "./components/TestJobList.svelte";
  import TestMatchPanel from "./components/TestMatchPanel.svelte";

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
  // the runs list stays open or closed across the polls
  let runsOpen = $state(true);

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
    the page refreshes every {POLL_SECONDS} s.
  </p>

  <section>
    <details class="fold" bind:open={runsOpen}>
      <summary>
        <h2>Runs</h2>
        {#if view}<span class="muted">{plural(view.runs.length, "run")}</span>{/if}
        {#if errors.runs || errors.stop}<span class="error">⚠ error</span>{/if}
      </summary>
      <Help panel="the runs list">
        <p>
          The cloud runs of the ledger and the local runs of runs/, newest first. A run that a
          spot reclaim relaunched shows as one row of its latest run, "run n of m" of the most its
          relaunches allow (the attempts of a promotion match are in the run's details and the
          generations); "earlier" shows the runs before it. Of each kind and size, the two
          latest such chains show, and the latest running or done one if neither of them is; a
          running or relaunching chain and the selected run always show, unless a filter leaves
          them out. "archived" holds the older ones; the ledger and runs/ keep every run, and
          /api/runs lists them all. A row's label is its start (UTC), size and commit; hover it for
          the run id, click it for its details and log.
        </p>
        <p>
          The size and outcome selects narrow the shown and the archived chains to those whose
          latest run has them, the chains that always show too; the choice lasts until the page
          is reloaded.
        </p>
        <p>
          Stop asks once and stops on the second click: a cloud host sees its stop marker within
          a minute, a local run gets TERM; both go on from there in the next run.
        </p>
      </Help>
      {#if errors.runs}<p class="error">{errors.runs}</p>{/if}
      {#if errors.stop}<p class="error">stop: {errors.stop}</p>{/if}
      {#if view}
        <RunTable
          runs={view.runs}
          sizes={defaults?.sizes ?? []}
          {selected}
          onselect={(id) => (selected = id)}
          onstop={stop}
        />
      {:else if !errors.runs}
        <p class="muted">loading…</p>
      {/if}
    </details>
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
    tests={tests?.jobs ?? []}
    onqueued={refreshJobs}
    onseries={refreshTests}
  />

  <TestMatchPanel {api} {defaults} {defaultsError} {generations} onstarted={refreshTests} />

  <TestJobList view={tests} error={errors.tests ?? null} onstop={stopTest} />

  <div class="row">
    <PricesPanel {api} />
    <MonthPanel {api} {month} error={errors.month ?? null} onsaved={(saved) => (month = saved)} />
  </div>
</main>

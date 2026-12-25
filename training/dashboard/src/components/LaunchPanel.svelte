<script lang="ts">
  import { onMount } from "svelte";
  import { Api, errorText } from "../lib/api";
  import {
    DEFAULT_BRANCH,
    MAX_RELAUNCHES,
    bidProblem,
    bidText,
    confirmText,
    deadlineText,
    gpuLabel,
    hostText,
    launchForm,
    launchProblem,
    planCommit,
    planSource,
    price,
    queuedStartText,
    score,
    usd,
  } from "../lib/format";
  import { missingSizesText } from "../lib/defaults";
  import { loopArgs, type LoopValues } from "../lib/loopoptions";
  import type { Defaults, Plan, Prices } from "../lib/types";
  import Help from "./Help.svelte";
  import LoopFields from "./LoopFields.svelte";

  interface Props {
    api: Api;
    defaults: Defaults | null;
    defaultsError: string | null;
    onqueued: () => void;
  }

  let { api, defaults, defaultsError, onqueued }: Props = $props();
  let commit = $state("");
  let branch = $state(DEFAULT_BRANCH);
  // GitHub's branches, master first; null until they have come
  let branches = $state<string[] | null>(null);
  let branchError = $state<string | null>(null);
  let size = $state(9);
  let hours = $state(18);
  let loopValues = $state<LoopValues>({});
  let advanced = $state("");
  let relaunchCount = $state(3);
  let bid = $state("");
  // a GPU such as L4, empty for the cheapest host
  let host = $state("");
  // the last spot survey, for the price and placement score of each GPU; null until it has come
  // ponytail: read on mount only, a refresh of the spot prices panel does not reach it
  let prices = $state<Prices | null>(null);
  let plan = $state<Plan | null>(null);
  let busy = $state(false);
  let error = $state<string | null>(null);

  // the time of a plan's deadline if confirmed now, which goes on each minute while it shows
  let now = $state(new Date());
  const MINUTE_MS = 60_000;

  $effect(() => {
    if (!plan) return;
    now = new Date();
    const timer = setInterval(() => (now = new Date()), MINUTE_MS);
    return () => clearInterval(timer);
  });

  async function makePlan() {
    const loop = loopArgs(defaults?.loop_options ?? [], loopValues, advanced);
    const problem =
      launchProblem(hours, relaunchCount, defaults?.max_relaunches) ??
      bidProblem(bid) ??
      loop.problem;
    if (problem || loop.args === null) {
      error = problem;
      return;
    }
    busy = true;
    error = null;
    plan = null;
    try {
      const fields = {
        commit,
        branch: branchError ? "" : branch,
        size,
        hours,
        loop_args: loop.args,
        relaunches: relaunchCount,
        ...(host ? { host_choice: host } : {}),
      };
      plan = await api.plan(launchForm(fields, bid));
    } catch (failure) {
      error = errorText(failure);
    } finally {
      busy = false;
    }
  }

  async function loadBranches() {
    try {
      branches = (await api.branches()).branches;
      branchError = null;
    } catch (failure) {
      branchError = errorText(failure);
    }
  }

  onMount(() => {
    loadBranches();
    // without the survey the choices show without price and score
    api.prices().then(
      (value) => (prices = value),
      () => {},
    );
  });

  async function confirm() {
    if (!plan) return;
    busy = true;
    try {
      await api.confirm(plan.plan_id);
      plan = null;
      onqueued();
    } catch (failure) {
      error = errorText(failure);
      plan = null;
    } finally {
      busy = false;
    }
  }
</script>

<section>
  <h2>Launch a cloud run</h2>
  <Help panel="launching a cloud run">
    <p>
      Plans a training run on a spot GPU host: the offers, the reservation and the month's cost.
      Nothing is spent until you confirm the plan.
    </p>
    <ul>
      <li>
        <strong>Branch</strong>: the run gets the head of the branch as GitHub has it when you
        plan, or when it starts if it is queued. <strong>Commit</strong>: a pushed hash, which
        overrides the branch and stays pinned.
      </li>
      <li>
        <strong>Relaunches</strong>: how many more hosts AWS may start after spot reclaims, in an
        Auto Scaling group of one host at a time, also while no dashboard runs. Waiting for a
        free host counts towards the hours. 0 launches a single host, or fails if there is none.
        <strong>Spot bid</strong>: the most a host may cost per hour, its spot max price; without
        one, the max price is the offer's price times the price factor.
        <strong>GPU</strong>: only hosts with this GPU, for the launch and its relaunches;
        without one, the cheapest host per game. Each GPU shows its cheapest price and best
        placement score of the last spot survey.
      </li>
      <li>
        A launch of a size goes on from its state (<code>training/state/&lt;size&gt;/</code>)
        and its published generations (<code>&lt;size&gt;/</code>) in the bucket, as a relaunch
        does.
      </li>
      <li>
        One host runs per size: a launch of a busy size is queued. The watcher, which starts the
        queued launches, runs in a dashboard's process only.
      </li>
    </ul>
  </Help>
  <div class="form-groups">
    <fieldset>
      <legend>what</legend>
      <label class="field">
        <span>size</span>
        {#if defaults}
          <select bind:value={size}>
            {#each defaults.sizes as option (option)}
              <option value={option}>{option}</option>
            {/each}
          </select>
        {:else}
          <span class={defaultsError ? "error" : "muted"}>{missingSizesText(defaultsError)}</span>
        {/if}
      </label>
      {#if branchError}
        <div class="field">
          <span>branch</span>
          <span class="error small">
            no branch list: {branchError}; {DEFAULT_BRANCH} unless a commit is given
            <button class="link" onclick={loadBranches}>retry</button>
          </span>
        </div>
      {:else}
        <label class="field">
          <span>branch</span>
          <select bind:value={branch} disabled={branches === null}>
            {#each branches ?? [DEFAULT_BRANCH] as option (option)}
              <option value={option}>{option}</option>
            {/each}
          </select>
        </label>
      {/if}
      <label class="field">
        <span>commit <span class="muted">optional</span></span>
        <input class="commit" placeholder="pushed hash" bind:value={commit} />
      </label>
    </fieldset>
    <fieldset>
      <legend>how long</legend>
      <label class="field">
        <span>hours</span>
        <span class="unit">
          <input class="number" type="number" min="0" step="0.5" bind:value={hours} /> h
        </span>
      </label>
      <label class="field">
        <span>relaunches</span>
        <span class="unit">
          <input
            class="number"
            type="number"
            min="0"
            max={defaults?.max_relaunches ?? MAX_RELAUNCHES}
            bind:value={relaunchCount}
          /> after a reclaim
        </span>
      </label>
      <label class="field">
        <span>spot bid <span class="muted">optional</span></span>
        <span class="unit">
          <input class="number" inputmode="decimal" placeholder="none" bind:value={bid} /> USD/h
        </span>
      </label>
      <label class="field">
        <span>GPU <span class="muted">optional</span></span>
        <select bind:value={host}>
          <option value="">cheapest</option>
          {#each defaults?.host_choices ?? [] as option (option)}
            <option value={option}>{gpuLabel(option, prices)}</option>
          {/each}
        </select>
      </label>
    </fieldset>
    <fieldset>
      <legend>loop</legend>
      {#if defaults}
        <LoopFields
          form="launch"
          options={defaults.loop_options ?? []}
          bind:values={loopValues}
          bind:advanced
        />
      {/if}
    </fieldset>
  </div>
  <button onclick={makePlan} disabled={busy || !defaults}>plan</button>
  {#if busy}<span class="muted">asking AWS…</span>{/if}
  {#if error}<p class="error">{error}</p>{/if}

  {#if plan}
    <h2>Offers</h2>
    <p>Runs {planSource(plan)}.</p>
    <table>
      <thead>
        <tr><th>region</th><th>zone</th><th>type</th><th>price</th><th>placement score</th></tr>
      </thead>
      <tbody>
        {#each plan.offers as offer, index (index)}
          <tr>
            <td>{offer.region}</td>
            <td>{offer.zone}</td>
            <td>{offer.instance_type} ({offer.gpu} {offer.gpu_gib} GiB)</td>
            <td>{price(offer.price_usd)}</td>
            <td>{score(offer.score)}</td>
          </tr>
        {/each}
      </tbody>
    </table>
    <p>
      Reservation: <strong>{plan.reservation.description}</strong>; deadline
      <strong>{deadlineText(plan, now)}</strong>; this month
      {usd(plan.month.counted_usd)} settled or reserved, {usd(plan.month.after_usd)} of
      {usd(plan.month.limit_usd)} with this run (per-run limit {usd(plan.run_limit_usd)}).
    </p>
    {#if bidText(plan)}<p>{bidText(plan)}</p>{/if}
    {#if hostText(plan)}<p>{hostText(plan)}</p>{/if}
    {#if plan.queued_behind}
      <p>
        Size {plan.size} is busy: the launch queues behind {plan.queued_behind}.
      </p>
      <p class="muted">
        Confirming queues it in the bucket, where every dashboard shows it and can cancel it. A
        dashboard's watcher starts it once the size's host has ended and its relaunches are done:
        planned again then, on {plan.branch} as GitHub has it then if you gave no
        commit, and
        {queuedStartText(plan)}. It approves this launch
        of {planCommit(plan)}, {plan.loop_args.join(" ")}, for {plan.hours} h and up to
        {plan.relaunches} relaunches after a spot reclaim.
      </p>
    {:else}
      <p class="muted">
        {#if plan.relaunches}
          The first offers of one region and GPU go in one Auto Scaling group, in which AWS starts
          one host at a time, the one with the most spare capacity at the lowest price, and waits
          if there is none.
        {:else}
          The offers of one region and GPU go in one request, in which AWS launches the one with
          the most spare capacity at the lowest price; if none starts, the next ones in order, at
          the same price or lower.
        {/if}
        Confirming approves this launch of commit {plan.commit},
        {plan.loop_args.join(" ")}, for {plan.hours} h and up to {plan.relaunches} relaunches
        after a spot reclaim.
      </p>
    {/if}
    <button class="primary" onclick={confirm} disabled={busy}>{confirmText(plan)}</button>
    <button onclick={() => (plan = null)} disabled={busy}>cancel</button>
  {/if}
</section>

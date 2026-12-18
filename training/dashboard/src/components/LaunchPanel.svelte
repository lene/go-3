<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import {
    MAX_RELAUNCHES,
    bidProblem,
    bidText,
    confirmText,
    launchForm,
    launchProblem,
    planCommit,
    price,
    queuedStartText,
    score,
    usd,
  } from "../lib/format";
  import { missingSizesText } from "../lib/defaults";
  import type { Defaults, Plan } from "../lib/types";

  interface Props {
    api: Api;
    defaults: Defaults | null;
    defaultsError: string | null;
    onqueued: () => void;
  }

  let { api, defaults, defaultsError, onqueued }: Props = $props();
  let commit = $state("");
  let size = $state(9);
  let hours = $state(18);
  let loopArgs = $state("--promotions 1");
  let relaunchCount = $state(3);
  let bid = $state("");
  let plan = $state<Plan | null>(null);
  let busy = $state(false);
  let error = $state<string | null>(null);

  async function makePlan() {
    const problem =
      launchProblem(hours, relaunchCount, defaults?.max_relaunches) ?? bidProblem(bid);
    if (problem) {
      error = problem;
      return;
    }
    busy = true;
    error = null;
    plan = null;
    try {
      const fields = { commit, size, hours, loop_args: loopArgs, relaunches: relaunchCount };
      plan = await api.plan(launchForm(fields, bid));
    } catch (failure) {
      error = errorText(failure);
    } finally {
      busy = false;
    }
  }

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
  <p>
    <label>commit <input class="commit" placeholder="master on GitHub" bind:value={commit} /></label>
  </p>
  <p>
    <label>
      size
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
    <label>hours <input class="number" type="number" min="0" step="0.5" bind:value={hours} /></label>
    <label>
      relaunches
      <input class="number" type="number" min="0" max={defaults?.max_relaunches ?? MAX_RELAUNCHES} bind:value={relaunchCount} />
    </label>
    <label>
      spot bid, USD/h
      <input class="number" inputmode="decimal" placeholder="none" bind:value={bid} />
    </label>
  </p>
  <p><label>loop arguments <input class="args" bind:value={loopArgs} /></label></p>
  <p class="muted">
    Without a commit, the run gets master as GitHub has it when you plan, or when it starts if
    it is queued; a commit must be pushed. Relaunches: how many times a spot reclaim relaunches
    the run. Spot bid: the most a host may cost per hour, its spot max price; without one, the
    max price is the offer's price times the price factor. One host runs per size: a launch of
    a busy size is queued. The watcher, which
    relaunches and starts the queued launches, runs in a dashboard's process only.
  </p>
  <button onclick={makePlan} disabled={busy || !defaults}>plan</button>
  {#if busy}<span class="muted">asking AWS…</span>{/if}
  {#if error}<p class="error">{error}</p>{/if}

  {#if plan}
    <h2>Offers</h2>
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
      Reservation: <strong>{plan.reservation.description}</strong>; this month
      {usd(plan.month.counted_usd)} settled or reserved, {usd(plan.month.after_usd)} of
      {usd(plan.month.limit_usd)} with this run (per-run limit {usd(plan.run_limit_usd)}).
    </p>
    {#if bidText(plan)}<p>{bidText(plan)}</p>{/if}
    {#if plan.queued_behind}
      <p>
        Size {plan.size} is busy: the launch queues behind {plan.queued_behind}.
      </p>
      <p class="muted">
        Confirming queues it in the bucket, where every dashboard shows it and can cancel it. A
        dashboard's watcher starts it once the size's host has ended and its relaunches are done:
        planned again then, on master as GitHub has it then if you gave no commit, and
        {queuedStartText(plan)}. It approves this launch
        of {planCommit(plan)}, {plan.loop_args.join(" ")}, for {plan.hours} h and up to
        {plan.relaunches} relaunches after a spot reclaim.
      </p>
    {:else}
      <p class="muted">
        The first offer is launched; if it fails, the next ones in order, at the same price or
        lower. Confirming approves this launch of commit {plan.commit},
        {plan.loop_args.join(" ")}, for {plan.hours} h and up to {plan.relaunches} relaunches
        after a spot reclaim.
      </p>
    {/if}
    <button class="primary" onclick={confirm} disabled={busy}>{confirmText(plan)}</button>
    <button onclick={() => (plan = null)} disabled={busy}>cancel</button>
  {/if}
</section>

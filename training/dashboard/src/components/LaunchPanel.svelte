<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import { MAX_RELAUNCHES, launchProblem, price, usd } from "../lib/format";
  import type { Defaults, Plan } from "../lib/types";

  interface Props {
    api: Api;
    defaults: Defaults | null;
    onqueued: () => void;
  }

  let { api, defaults, onqueued }: Props = $props();
  let commit = $state("");
  let size = $state(9);
  let hours = $state(18);
  let loopArgs = $state("--promotions 1");
  let relaunchCount = $state(3);
  let plan = $state<Plan | null>(null);
  let busy = $state(false);
  let error = $state<string | null>(null);
  let queued = $state<string | null>(null);

  async function makePlan() {
    const problem = launchProblem(size, hours, relaunchCount, defaults?.max_relaunches);
    if (problem) {
      error = problem;
      return;
    }
    busy = true;
    error = null;
    queued = null;
    plan = null;
    try {
      plan = await api.plan({ commit, size, hours, loop_args: loopArgs, relaunches: relaunchCount });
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
      const job = await api.confirm(plan.plan_id);
      queued = job.description;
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
      <select bind:value={size}>
        {#each defaults?.sizes ?? [5, 7, 9] as option (option)}
          <option value={option}>{option}</option>
        {/each}
      </select>
    </label>
    <label>hours <input class="number" type="number" min="0" step="0.5" bind:value={hours} /></label>
    <label>
      relaunches
      <input class="number" type="number" min="0" max={defaults?.max_relaunches ?? MAX_RELAUNCHES} bind:value={relaunchCount} />
    </label>
  </p>
  <p><label>loop arguments <input class="args" bind:value={loopArgs} /></label></p>
  <p class="muted">
    Without a commit, the run gets master as GitHub has it when you plan; a commit must be pushed.
    Relaunches: how many times a spot reclaim relaunches the run; the watcher runs in the
    dashboard's process only.
  </p>
  <button onclick={makePlan} disabled={busy}>plan</button>
  {#if busy}<span class="muted">asking AWS…</span>{/if}
  {#if error}<p class="error">{error}</p>{/if}
  {#if queued}<p>queued: {queued}</p>{/if}

  {#if plan}
    <h2>Offers</h2>
    <table>
      <thead><tr><th>region</th><th>zone</th><th>type</th><th>price</th></tr></thead>
      <tbody>
        {#each plan.offers as offer, index (index)}
          <tr>
            <td>{offer.region}</td>
            <td>{offer.zone}</td>
            <td>{offer.instance_type} ({offer.gpu} {offer.gpu_gib} GiB)</td>
            <td>{price(offer.price_usd)}</td>
          </tr>
        {/each}
      </tbody>
    </table>
    <p>
      Reservation: <strong>{plan.reservation.description}</strong>; this month
      {usd(plan.month.counted_usd)} settled or reserved, {usd(plan.month.after_usd)} of
      {usd(plan.month.limit_usd)} with this run (per-run limit {usd(plan.run_limit_usd)}).
    </p>
    <p class="muted">
      The first offer is launched; if it fails, the next ones in order, at the same price or lower.
      Confirming approves this launch of commit {plan.commit}, {plan.loop_args.join(" ")}, for
      {plan.hours} h and up to
      {plan.relaunches} relaunches after a spot reclaim.
    </p>
    <button class="primary" onclick={confirm} disabled={busy}>
      confirm: reserve {usd(plan.reservation.usd)} and launch
    </button>
    <button onclick={() => (plan = null)} disabled={busy}>cancel</button>
  {/if}
</section>

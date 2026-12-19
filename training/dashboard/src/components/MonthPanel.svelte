<script lang="ts">
  import type { Api } from "../lib/api";
  import { monthLines, usd } from "../lib/format";
  import { saveMonthLimit } from "../lib/month";
  import type { Month } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    api: Api;
    month: Month | null;
    error: string | null;
    onsaved: (month: Month) => void;
  }

  let { api, month, error, onsaved }: Props = $props();
  let limit = $state<number | null>(null);
  let limitError = $state<string | null>(null);
  let saving = $state(false);
  // whether the input has the limit yet: a poll must not reset a limit being edited
  let filled = false;

  $effect(() => {
    if (month && !filled) {
      limit = month.month_limit_usd;
      filled = true;
    }
  });

  async function save() {
    saving = true;
    const saved = await saveMonthLimit(api, limit);
    saving = false;
    limitError = saved.error;
    if (saved.month) {
      limit = saved.month.month_limit_usd;
      onsaved(saved.month);
    }
  }
</script>

<section>
  <h2>Cloud budget this month</h2>
  <Help panel="the month">
    <p>
      The spending limit of this calendar month's cloud runs. A launch reserves the most its run
      may cost (its hours at the highest price); the reservation is held against the limit until
      the run has ended and a dashboard settles it at the real cost. So the budget is: what ended
      runs really cost, plus what runs not ended yet hold, which together are what the limit is
      checked against, and the rest is left for new launches. Set writes the limit, which
      cloud-run reads too; it must be at least the per-run limit{month
        ? ` of ${usd(month.run_limit_usd)}`
        : ""} and what the month counts already.
    </p>
  </Help>
  {#if error}<p class="error">{error}</p>{/if}
  {#if month}
    <p><strong>{month.month}</strong></p>
    <ul>
      {#each monthLines(month) as line (line)}<li>{line}</li>{/each}
    </ul>
    <p>
      <label>
        monthly limit, USD
        <input class="number" type="number" min={month.run_limit_usd} step="any" bind:value={limit} />
      </label>
      <button onclick={save} disabled={saving}>set</button>
    </p>
    {#if limitError}<p class="error">{limitError}</p>{/if}
    <p class="muted">per-run limit {usd(month.run_limit_usd)}</p>
  {/if}
</section>

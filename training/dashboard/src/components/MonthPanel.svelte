<script lang="ts">
  import type { Api } from "../lib/api";
  import { monthFigures, usd } from "../lib/format";
  import { saveMonthLimit } from "../lib/month";
  import type { Month } from "../lib/types";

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
  <h2>Month</h2>
  {#if error}<p class="error">{error}</p>{/if}
  {#if month}
    <p><strong>{month.month}</strong>: {monthFigures(month)}</p>
    <p>
      <label>
        monthly limit, USD
        <input class="number" type="number" min={month.run_limit_usd} step="any" bind:value={limit} />
      </label>
      <button onclick={save} disabled={saving}>set</button>
    </p>
    {#if limitError}<p class="error">{limitError}</p>{/if}
    <p class="muted">
      per-run limit {usd(month.run_limit_usd)}; the monthly limit must be at least that and what the
      month counts already. A run counts its full reservation until a dashboard settles it at its
      cost once it has ended
    </p>
  {/if}
</section>

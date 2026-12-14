<script lang="ts">
  import { usd } from "../lib/format";
  import type { Month } from "../lib/types";

  interface Props {
    month: Month | null;
    error: string | null;
  }

  let { month, error }: Props = $props();
</script>

<section>
  <h2>Month</h2>
  {#if error}<p class="error">{error}</p>{/if}
  {#if month}
    <p>
      <strong>{month.month}</strong>: {usd(month.reserved_usd)} of {usd(month.month_limit_usd)}
      reserved
    </p>
    <p class="muted">per-run limit {usd(month.run_limit_usd)}; a run keeps its full reservation</p>
  {/if}
</section>

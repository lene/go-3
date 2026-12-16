<script lang="ts">
  import { monthFigures, usd } from "../lib/format";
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
    <p><strong>{month.month}</strong>: {monthFigures(month)}</p>
    <p class="muted">
      per-run limit {usd(month.run_limit_usd)}; a run counts its full reservation until a dashboard
      settles it at its cost once it has ended
    </p>
  {/if}
</section>

<script lang="ts">
  import { onMount } from "svelte";
  import { Api, errorText } from "../lib/api";
  import { price, score, time } from "../lib/format";
  import type { Prices } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    api: Api;
  }

  let { api }: Props = $props();
  let prices = $state<Prices | null>(null);
  let busy = $state(false);
  let error = $state<string | null>(null);

  async function load(refresh: boolean) {
    busy = true;
    try {
      prices = await api.prices(refresh);
      error = null;
    } catch (failure) {
      error = errorText(failure);
    } finally {
      busy = false;
    }
  }

  onMount(() => {
    load(false);
  });
</script>

<section>
  <h2>Spot prices</h2>
  <Help panel="spot prices">
    <p>
      The cheapest GPU spot offers of the regions of the stack, of the last survey: their price
      and AWS's placement score of their zone, 1 to 10, which ranks offers of one price. Refresh
      surveys the regions again; a survey that fails keeps the last list.
    </p>
  </Help>
  <button onclick={() => load(true)} disabled={busy}>refresh</button>
  {#if busy}<span class="muted">surveying the regions…</span>{/if}
  {#if error}<p class="error">{error}</p>{/if}
  {#if prices}
    {#if prices.error}<p class="error">{prices.error} (the list is of the last survey)</p>{/if}
    <table>
      <thead>
        <tr><th>region</th><th>zone</th><th>type</th><th>price</th><th>placement score</th></tr>
      </thead>
      <tbody>
        {#each prices.offers as offer, index (index)}
          <tr>
            <td>{offer.region}</td>
            <td>{offer.zone}</td>
            <td>{offer.instance_type}</td>
            <td>{price(offer.price_usd)}</td>
            <td>{score(offer.score)}</td>
          </tr>
        {/each}
      </tbody>
    </table>
    {#if prices.no_scores}<p class="muted">{prices.no_scores}</p>{/if}
    <p class="muted">
      surveyed {time(prices.surveyed_at)}{prices.excluded_by_errors.length
        ? `; excluded by AWS errors: ${prices.excluded_by_errors.join(", ")}`
        : ""}
    </p>
  {/if}
</section>

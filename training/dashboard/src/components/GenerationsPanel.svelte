<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import {
    count,
    finalLoss,
    generationZeroText,
    komi,
    offersGenerationZero,
    promotion,
    rating,
    recentGenerations,
    rejections,
    testResult,
    where,
  } from "../lib/evaluation";
  import { time } from "../lib/format";
  import { isOpen, remember } from "../lib/folds.svelte";
  import type { GenerationRow, GenerationsView, Job } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    api: Api;
    view: GenerationsView | null;
    error: string | null;
    jobs: Job[];
    onqueued: () => void;
  }

  let { api, view, error, jobs, onqueued }: Props = $props();
  let creating = $state<number | null>(null);
  let zeroErrors = $state<Record<number, string | null>>({});

  async function createZero(size: number) {
    creating = size;
    try {
      await api.createGenerationZero(size);
      zeroErrors[size] = null;
      onqueued();
    } catch (failure) {
      zeroErrors[size] = errorText(failure);
    } finally {
      creating = null;
    }
  }
</script>

{#snippet table(rows: GenerationRow[])}
  <table>
    <thead>
      <tr>
        <th>gen</th>
        <th>stored</th>
        <th>promotion</th>
        <th>rejected</th>
        <th>final loss</th>
        <th>records</th>
        <th>komi</th>
        <th>rating</th>
        <th>test matches</th>
      </tr>
    </thead>
    <tbody>
      {#each rows as row (row.generation)}
        <tr>
          <td>{row.generation}</td>
          <td>{where(row)}</td>
          <td>{promotion(row.promotion)}</td>
          <td class="wrap">{rejections(row.rejections)}</td>
          <td>{finalLoss(row.training)}</td>
          <td>{count(row.training?.records)}</td>
          <td>{komi(row.komi)}</td>
          <td>{rating(row.rating)}</td>
          <td class="wrap">
            {#each row.tests as line, index (index)}
              <div>{testResult(line)}</div>
            {/each}
          </td>
        </tr>
      {/each}
    </tbody>
  </table>
{/snippet}

<section>
  <h2>Generations</h2>
  <Help panel="generations">
    <p>
      Each size's generations, of the local store and of the bucket. Promotion matches from the
      match logs of the store, the bucket and the cloud state; the rating is a Bradley–Terry fit
      on the Elo scale over every promotion and test game, generation 0 at 0, made again on every
      refresh.
    </p>
  </Help>
  {#if error}<p class="error">{error}</p>{/if}
  {#if view?.bucket_error}<p class="error">bucket: {view.bucket_error}</p>{/if}
  {#if view}
    {#each view.sizes as size (size.size)}
      <h3>Size {size.size}</h3>
      {#if offersGenerationZero(size, jobs)}
        <p>
          <button onclick={() => createZero(size.size)} disabled={creating !== null}>
            create generation 0
          </button>
          <span class="muted">{generationZeroText(size)}</span>
        </p>
      {/if}
      {#if zeroErrors[size.size]}<p class="error">{zeroErrors[size.size]}</p>{/if}
      {#if size.generations.length === 0}
        <p class="muted">No promoted generation in the store or the bucket.</p>
      {:else}
        {@const { older, recent } = recentGenerations(size.generations)}
        {#if older.length}
          <details
            open={isOpen(`older-${size.size}`)}
            ontoggle={remember(`older-${size.size}`)}
          >
            <summary>{older.length} older generations</summary>
            {@render table(older)}
          </details>
        {/if}
        {@render table(recent)}
      {/if}
      {#if size.bots.length}
        <p>
          Bots:
          {#each size.bots as bot, index (bot.strategy)}
            {index ? ", " : ""}{bot.strategy}
            {rating(bot.rating)} ({bot.games} games)
          {/each}
        </p>
      {/if}
      {#if size.tests.length}
        <details open={isOpen(`tests-${size.size}`)} ontoggle={remember(`tests-${size.size}`)}>
          <summary>Test log of size {size.size}: {size.tests.length} test matches</summary>
          <table>
            <thead>
              <tr>
                <th>finished</th>
                <th>gen</th>
                <th>result</th>
                <th>by colour</th>
                <th>simulations</th>
                <th>komi</th>
                <th>seed</th>
                <th>games on the server</th>
              </tr>
            </thead>
            <tbody>
              {#each size.tests as line, index (index)}
                <tr>
                  <td>{time(line.finished)}</td>
                  <td>{line.player}</td>
                  <td>{testResult(line)}</td>
                  <td>{line.wins_as_black} as Black, {line.wins_as_white} as White</td>
                  <td>{line.simulations}</td>
                  <td>{komi(line.komi)}</td>
                  <td>{line.seed}</td>
                  <td class="wrap">{line.game_ids.join(", ")}</td>
                </tr>
              {/each}
            </tbody>
          </table>
        </details>
      {/if}
    {/each}
  {:else if !error}
    <p class="muted">loading…</p>
  {/if}
</section>

<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import {
    count,
    finalLoss,
    gains,
    generationZeroText,
    komi,
    offersGenerationZero,
    offersSeries,
    promotion,
    rating,
    recentGenerations,
    rejections,
    seriesText,
    testPlayer,
    testResult,
    where,
  } from "../lib/evaluation";
  import { time } from "../lib/format";
  import { isOpen, remember } from "../lib/folds.svelte";
  import type { GenerationRow, GenerationsView, Job, TestJob } from "../lib/types";
  import Help from "./Help.svelte";
  import StrengthCharts from "./StrengthCharts.svelte";

  interface Props {
    api: Api;
    view: GenerationsView | null;
    error: string | null;
    jobs: Job[];
    /** The test matches, among which are the bot series that the panel started. */
    tests: TestJob[];
    onqueued: () => void;
    /** A bot series has been queued: the test matches are read again. */
    onseries: () => void;
  }

  let { api, view, error, jobs, tests, onqueued, onseries }: Props = $props();
  let creating = $state<number | null>(null);
  let zeroErrors = $state<Record<number, string | null>>({});
  let starting = $state<number | null>(null);
  let seriesErrors = $state<Record<number, string | null>>({});

  async function startSeries(size: number) {
    starting = size;
    try {
      await api.startSeries(size);
      seriesErrors[size] = null;
      onseries();
    } catch (failure) {
      seriesErrors[size] = errorText(failure);
    } finally {
      starting = null;
    }
  }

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
        <th>gain</th>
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
          <td>{gains(row.training)}</td>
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
    <p>
      The rating is Elo: 400 points apart is 10 to 1 odds of winning a game, so +200 means about
      3 to 1 against generation 0, and a bot's rating is on the same scale. The final loss is the
      policy loss plus the value loss on the games trained on, in the last epoch: lower is a
      better fit to those games, not necessarily a stronger player. The gain is how far the kept
      epoch's losses on held-out games are below those of a network that knows nothing, which
      finds every move equally likely and every position even: near 0, the network has learned
      nothing that holds for games it has not seen. The win rate is against
      the bots, mostly those of the bot series, which plays on this machine when you start it and
      on a cloud host launched with --bot-series; once a generation wins 90% of its games against
      every bot, it tells no more and is not offered.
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
      {#if seriesText(size.series)}
        <p>
          {#if offersSeries(size.series, tests, size.size)}
            <button onclick={() => startSeries(size.size)} disabled={starting !== null}>
              play bot series
            </button>
          {/if}
          <span class="muted">{seriesText(size.series)}</span>
        </p>
      {/if}
      {#if seriesErrors[size.size]}<p class="error">{seriesErrors[size.size]}</p>{/if}
      {#if size.generations.length > 1}<StrengthCharts rows={size.generations} />{/if}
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
                  <td>{testPlayer(line)}</td>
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

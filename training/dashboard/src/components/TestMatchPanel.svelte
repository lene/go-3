<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import {
    MAX_GAMES,
    MAX_SIMULATIONS,
    SERVER_MAX_GAMES,
    SIMULATIONS,
    noLocalGenerationText,
    strategies,
    testProblem,
  } from "../lib/evaluation";
  import { missingSizesText } from "../lib/defaults";
  import type { Defaults, GenerationsView, Played, TestForm } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    api: Api;
    defaults: Defaults | null;
    defaultsError: string | null;
    generations: GenerationsView | null;
    onstarted: () => void;
  }

  let { api, defaults, defaultsError, generations, onstarted }: Props = $props();
  let size = $state(5);
  let generation = $state(0);
  let against = $state<"bot" | "generation">("bot");
  let bot = $state("closestToCenter");
  let opponentGeneration = $state(0);
  let games = $state(10);
  let simulations = $state(SIMULATIONS);
  // the served default replaces the page's once, unless the operator has changed it already
  let simulationsServed = false;
  let played = $state<Played>("engine");
  let seed = $state("");
  let error = $state<string | null>(null);
  let started = $state<string | null>(null);

  // only the generations of the local store can play here
  const local = $derived(
    generations?.sizes
      .find((entry) => entry.size === size)
      ?.generations.filter((row) => row.local)
      .map((row) => row.generation) ?? [],
  );
  const known = $derived(defaults?.strategies ?? []);

  $effect(() => {
    if (defaults && !simulationsServed) {
      if (simulations === SIMULATIONS) simulations = defaults.simulations;
      simulationsServed = true;
    }
  });

  // a size's choices are its local generations: the latest plays, generation 0 is the opponent
  $effect(() => {
    if (local.length && !local.includes(generation)) generation = local[local.length - 1];
    if (local.length && !local.includes(opponentGeneration)) opponentGeneration = local[0];
  });

  function form(): TestForm {
    const opponent =
      against === "bot"
        ? { strategy: strategies(bot).join(",") }
        : { generation: opponentGeneration };
    const chosen: TestForm = { size, generation, opponent, games, simulations, played };
    return seed.trim() ? { ...chosen, seed: Number(seed) } : chosen;
  }

  async function start() {
    const test = form();
    error = testProblem(test, {
      local,
      strategies: known,
      maxGames: defaults?.max_games ?? MAX_GAMES,
      serverMaxGames: defaults?.server_max_games ?? SERVER_MAX_GAMES,
      maxSimulations: defaults?.max_simulations ?? MAX_SIMULATIONS,
    });
    started = null;
    if (error) return;
    try {
      const job = await api.startTest(test);
      started = job.description;
      onstarted();
    } catch (failure) {
      error = errorText(failure);
    }
  }
</script>

<section>
  <h2>Test match</h2>
  <Help panel="the test match">
    <p>
      A generation of the local store against SetStrategy bots or another local generation, at
      the generation's komi, colours alternating. On the engine: many games at a time, results
      only. On a server: a few games, each with its id for GDXClient --replay. Its result goes to
      the test log &lt;store&gt;/&lt;size&gt;/tests.jsonl; it never promotes.
    </p>
  </Help>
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
    <label>
      generation
      <select bind:value={generation}>
        {#each local as option (option)}
          <option value={option}>{option}</option>
        {/each}
      </select>
    </label>
    {#if !local.length}
      <span class="muted">
        {noLocalGenerationText(size, generations?.sizes.find((entry) => entry.size === size))}
      </span>
    {/if}
  </p>
  <p>
    against
    <label><input type="radio" bind:group={against} value="bot" /> bot</label>
    <label><input type="radio" bind:group={against} value="generation" /> generation</label>
    {#if against === "bot"}
      <input class="args" list="strategies" bind:value={bot} />
      <datalist id="strategies">
        {#each known as name (name)}<option value={name}></option>{/each}
      </datalist>
    {:else}
      <select bind:value={opponentGeneration}>
        {#each local as option (option)}
          <option value={option}>{option}</option>
        {/each}
      </select>
    {/if}
  </p>
  {#if against === "bot"}
    <p class="muted">
      strategies with commas in between, narrowed down in order: {known.join(", ")}
    </p>
  {/if}
  <p>
    <label>games <input type="number" min="2" step="2" bind:value={games} /></label>
    <label>simulations <input type="number" min="1" bind:value={simulations} /></label>
    <label>seed <input placeholder="from the clock" bind:value={seed} /></label>
    <label>
      on the
      <select bind:value={played}>
        <option value="engine">engine</option>
        <option value="server">server</option>
      </select>
    </label>
  </p>
  <button onclick={start} disabled={!defaults}>start</button>
  {#if error}<p class="error">{error}</p>{/if}
  {#if started}<p>queued: {started}</p>{/if}
</section>

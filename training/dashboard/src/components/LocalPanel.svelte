<script lang="ts">
  import { Api, errorText } from "../lib/api";
  import { missingSizesText } from "../lib/defaults";
  import { loopArgs, type LoopValues } from "../lib/loopoptions";
  import type { Defaults } from "../lib/types";
  import Help from "./Help.svelte";
  import LoopFields from "./LoopFields.svelte";

  interface Props {
    api: Api;
    defaults: Defaults | null;
    defaultsError: string | null;
    onstarted: () => void;
  }

  let { api, defaults, defaultsError, onstarted }: Props = $props();
  let size = $state(5);
  let loopValues = $state<LoopValues>({});
  let advanced = $state("");
  let error = $state<string | null>(null);
  let started = $state<string | null>(null);

  async function start() {
    const loop = loopArgs(defaults?.loop_options ?? [], loopValues, advanced);
    if (loop.args === null) {
      error = loop.problem;
      started = null;
      return;
    }
    try {
      const run = await api.startLocal({ size, loop_args: loop.args });
      started = `${run.run_id}, process ${run.pid}`;
      error = null;
      onstarted();
    } catch (failure) {
      error = errorText(failure);
      started = null;
    }
  }
</script>

<section>
  <h2>Start a local run</h2>
  <Help panel="starting a local run">
    <p>
      promotion-loop on this machine, its log in runs/, with the model bucket: it goes on from the
      size's state there, pushes its own and publishes its promotions. Refused while a cloud run of
      the size runs. A stop sends TERM, and the next run goes on.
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
  </p>
  {#if defaults}
    <fieldset class="local-loop">
      <legend>loop</legend>
      <LoopFields
        form="local"
        options={defaults.loop_options ?? []}
        bind:values={loopValues}
        bind:advanced
      />
    </fieldset>
  {/if}
  <button onclick={start} disabled={!defaults}>start</button>
  {#if error}<p class="error">{error}</p>{/if}
  {#if started}<p>started {started}</p>{/if}
</section>

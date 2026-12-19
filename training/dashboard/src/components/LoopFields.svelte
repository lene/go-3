<script lang="ts">
  import { startValues, type LoopValues } from "../lib/loopoptions";
  import type { LoopOption } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    /** The loop options of the defaults, which have come before the fields show. */
    options: LoopOption[];
    values: LoopValues;
    advanced: string;
  }

  let { options, values = $bindable(), advanced = $bindable() }: Props = $props();

  // the fields start at their defaults
  $effect.pre(() => {
    const missing = options.some((option) => !(option.name in values));
    if (missing) values = startValues(options, values);
  });

  // "max_rejections" as "max rejections"
  function label(option: LoopOption): string {
    return option.name.replaceAll("_", " ");
  }
</script>

<Help panel="the loop options">
  <p>
    The loop gets the promotions and the fields that differ from their default, then the
    advanced text, with any other option of promotion-loop. An option is a field or in the
    advanced text, not both; an emptied field keeps its default.
  </p>
  <ul>
    {#each options as option (option.name)}
      <li><strong>{option.option}</strong>: {option.help}</li>
    {/each}
  </ul>
</Help>
<div class="loop-fields">
  {#each options as option (option.name)}
    <label class="field" title={`${option.option}: ${option.help}`}>
      <span>
        {label(option)}
        {#if option.default !== null}<span class="muted">default {option.default}</span>{/if}
      </span>
      <input
        class="number"
        type="number"
        min={option.default === null ? 1 : undefined}
        bind:value={values[option.name]}
      />
    </label>
  {/each}
</div>
<label class="field">
  <span>advanced <span class="muted">optional, e.g. --device cpu</span></span>
  <input class="args" placeholder="other loop options" bind:value={advanced} />
</label>

<script lang="ts">
  import { isOpen, remember } from "../lib/folds.svelte";
  import { PROMOTIONS, startValues, type LoopValues } from "../lib/loopoptions";
  import type { LoopOption } from "../lib/types";
  import Help from "./Help.svelte";

  interface Props {
    /** The loop options of the defaults, which have come before the fields show. */
    options: LoopOption[];
    values: LoopValues;
    advanced: string;
    /** Which form the fields are of, to tell the folds of the two apart. */
    form: string;
  }

  let { options, values = $bindable(), advanced = $bindable(), form }: Props = $props();

  // the fields start at their defaults
  $effect.pre(() => {
    const missing = options.some((option) => !(option.name in values));
    if (missing) values = startValues(options, values);
  });

  // the fields outside the advanced options: the goal and how many rejections of one
  // promotion the run allows before it gives up
  const FRONT = [PROMOTIONS, "max_rejections"];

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
{#snippet numberField(option: LoopOption)}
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
{/snippet}
<div class="loop-fields">
  {#each options.filter((option) => FRONT.includes(option.name)) as option (option.name)}
    {@render numberField(option)}
  {/each}
</div>
<details
  class="advanced-options"
  open={isOpen(`advanced-${form}`)}
  ontoggle={remember(`advanced-${form}`)}
>
  <summary>advanced options</summary>
  <div class="loop-fields">
    {#each options.filter((option) => !FRONT.includes(option.name)) as option (option.name)}
      {@render numberField(option)}
    {/each}
  </div>
  <label class="field">
    <span>other options <span class="muted">optional, e.g. --device cpu</span></span>
    <input class="args" placeholder="other loop options" bind:value={advanced} />
  </label>
</details>

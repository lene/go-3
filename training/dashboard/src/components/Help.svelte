<script lang="ts">
  import type { Snippet } from "svelte";
  import { isOpen, remember } from "../lib/folds.svelte";

  // a panel's explanation: one line while it is closed
  interface Props {
    /** The panel it explains, which assistive technology names with it. */
    panel: string;
    children: Snippet;
  }

  let { panel, children }: Props = $props();
</script>

<details class="help" open={isOpen(`help-${panel}`)} ontoggle={remember(`help-${panel}`)}>
  <summary aria-label={`help on ${panel}`}>help</summary>
  <div class="help-text">{@render children()}</div>
</details>

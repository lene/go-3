<script lang="ts">
  import type { Snippet } from "svelte";

  // a panel's explanation: one line while it is closed
  interface Props {
    /** The panel it explains, which assistive technology names with it. */
    panel: string;
    children: Snippet;
  }

  let { panel, children }: Props = $props();
</script>

<details class="help">
  <summary aria-label={`help on ${panel}`}>help</summary>
  <div class="help-text">{@render children()}</div>
</details>

// The runs list's size and outcome filter: it narrows relaunch chains (`chains.ts`) by their latest
// runs, the chains shown and the archived ones alike.

import type { Chain, Shelved } from "./chains";
import type { Outcome } from "./types";

/** The chains of a size and of an outcome of their latest runs; null for all. */
export interface ChainFilter {
  size: number | null;
  outcome: Outcome | null;
}

export const ALL_CHAINS: ChainFilter = { size: null, outcome: null };

/** What the runs list says when the filter leaves no chain. */
export const NO_MATCH = "no run matches";

export function matches(chain: Chain, filter: ChainFilter): boolean {
  const latest = chain.latest;
  return (
    (filter.size === null || latest.size === filter.size) &&
    (filter.outcome === null || latest.outcome === filter.outcome)
  );
}

/** The chains of `grouped` that the filter keeps, in their order. */
export function filterChains(grouped: readonly Chain[], filter: ChainFilter): Chain[] {
  return grouped.filter((chain) => matches(chain, filter));
}

/** The shown and the archived chains of `shelved` that the filter keeps. */
export function filterShelved(shelved: Shelved, filter: ChainFilter): Shelved {
  return {
    shown: filterChains(shelved.shown, filter),
    archived: filterChains(shelved.archived, filter),
  };
}

/** The outcome select's choices: the outcomes of the chains' latest runs, alphabetically, with
 * `chosen` among them, so that a choice stays when no chain has it any more. */
export function outcomeChoices(grouped: readonly Chain[], chosen: Outcome | null): Outcome[] {
  const all = grouped.map((chain) => chain.latest.outcome);
  return [...new Set(chosen === null ? all : [...all, chosen])].sort();
}

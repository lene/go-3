// The runs list's size and outcome filter: it narrows relaunch chains (`chains.ts`) by their latest
// runs, the chains shown and the archived ones alike.

import { shelve, type Chain, type Shelved } from "./chains";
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

/** What the runs list shows of `grouped`: the chains it shows and those it archives
 * (`shelve`), each narrowed by the filter afterwards, so that the filter does not move a chain
 * from the archive to the shown ones; it narrows the chains that always show too. */
export function visibleChains(
  grouped: readonly Chain[],
  selected: string | null,
  filter: ChainFilter,
): Shelved {
  const shelved = shelve(grouped, selected);
  return {
    shown: filterChains(shelved.shown, filter),
    archived: filterChains(shelved.archived, filter),
  };
}

function filtering(filter: ChainFilter): boolean {
  return filter.size !== null || filter.outcome !== null;
}

/** The hint of a filter whose matching chains are all archived, which the folded archive would
 * hide; null otherwise. */
export function archivedHint(visible: Shelved, filter: ChainFilter): string | null {
  const count = visible.archived.length;
  if (!filtering(filter) || visible.shown.length > 0 || count === 0) return null;
  return count === 1 ? "1 matching chain is archived" : `${count} matching chains are archived`;
}

/** The outcome select's choices: the outcomes of the chains' latest runs, alphabetically, with
 * `chosen` among them, so that a choice stays when no chain has it any more. */
export function outcomeChoices(grouped: readonly Chain[], chosen: Outcome | null): Outcome[] {
  const all = grouped.map((chain) => chain.latest.outcome);
  const outcomes = new Set(chosen === null ? all : [...all, chosen]);
  return [...outcomes].sort((a, b) => a.localeCompare(b));
}

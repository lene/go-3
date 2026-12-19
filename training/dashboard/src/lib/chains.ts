// The runs list as relaunch chains: a reclaimed cloud run and the runs that relaunched it, linked
// by `relaunch.parent` and `relaunch.relaunched_as`, show as one row of the latest run.

import { NONE } from "./format";
import type { Run } from "./types";

export interface Chain {
  /** The id of the chain's first run, a key that stays when a relaunch joins the chain. */
  key: string;
  latest: Run;
  /** The runs before the latest, latest first. */
  earlier: Run[];
  /** The latest run's place in the chain, from 1: its relaunches used and one, at least the runs
   * listed. */
  attempt: number;
  /** The most runs the chain can have: its first and every relaunch it is allowed. */
  attempts: number;
}

function links(run: Run): string[] {
  const relaunch = run.relaunch;
  return relaunch ? [relaunch.parent, relaunch.relaunched_as].filter((id) => id !== null) : [];
}

/** The ids linked to a run in either direction, of the runs listed only. */
function neighbours(runs: readonly Run[]): (id: string) => string[] {
  const listed = new Set(runs.map((run) => run.run_id));
  const pairs = runs.flatMap((run) =>
    links(run)
      .filter((id) => listed.has(id))
      .flatMap((id) => [
        [run.run_id, id],
        [id, run.run_id],
      ]),
  );
  return (id) => pairs.filter(([from]) => from === id).map(([, to]) => to);
}

/** The ids of the chain of `start`: every run linked to it, directly or through others. */
function reach(start: string, linked: (id: string) => string[]): Set<string> {
  const grow = (seen: Set<string>, todo: string[]): Set<string> => {
    const next = [...new Set(todo)].filter((id) => !seen.has(id));
    return next.length === 0 ? seen : grow(new Set([...seen, ...next]), next.flatMap(linked));
  };
  return grow(new Set(), [start]);
}

/** The runs as chains, the runs in the order the API lists them, newest first: each chain's
 * latest run is its first in that order, and the chains go by their latest runs. */
export function chains(runs: readonly Run[]): Chain[] {
  const linked = neighbours(runs);
  const placed = new Set<string>();
  return runs.flatMap((run) => {
    if (placed.has(run.run_id)) return [];
    const members = reach(run.run_id, linked);
    const chain = runs.filter((other) => members.has(other.run_id));
    chain.forEach((other) => placed.add(other.run_id));
    const [latest, ...earlier] = chain;
    // the runs listed, or more if earlier runs of the chain are no longer listed
    const attempt = Math.max(chain.length, (latest.relaunch?.used ?? 0) + 1);
    const allowed = latest.relaunch?.allowed ?? 0;
    return [
      {
        key: chain[chain.length - 1].run_id,
        latest,
        earlier,
        attempt,
        attempts: Math.max(attempt, 1 + allowed),
      },
    ];
  });
}

/** The attempt column: the latest run's place in its chain of the most it can have; none for a
 * local run, which is not relaunched. */
export function attemptText(chain: Chain): string {
  return chain.latest.relaunch ? `attempt ${chain.attempt} of ${chain.attempts}` : NONE;
}

/** The attempt column of the earlier run at `index` of a chain, latest first. */
export function earlierAttemptText(chain: Chain, index: number): string {
  return `attempt ${chain.attempt - 1 - index}`;
}

/** The chain under whose latest run `runId` is hidden, an earlier run of it; none if the run is
 * a chain's latest, not listed or null. */
export function hidingChain(grouped: readonly Chain[], runId: string | null): Chain | undefined {
  return grouped.find((chain) => chain.earlier.some((run) => run.run_id === runId));
}

/** The chains of each kind and size that the runs list shows; the older ones are archived. */
const RECENT_CHAINS = 2;

/** The chains a runs list shows and those it folds away as archived, both in the order given. */
export interface Shelved {
  shown: Chain[];
  archived: Chain[];
}

/** Whether a chain is successful: still going (booting or running) or done; stopped is not. */
function successful(chain: Chain): boolean {
  return chain.latest.running || chain.latest.outcome === "done";
}

/** Whether a chain shows whatever its age: it runs, waits for a relaunch or has the selected
 * run. */
function pinned(chain: Chain, selected: string | null): boolean {
  const { latest } = chain;
  return (
    latest.running ||
    latest.relaunch?.pending === true ||
    [latest, ...chain.earlier].some((run) => run.run_id === selected)
  );
}

/** The chains shown: the two latest of each kind and size and, if neither is successful, the
 * latest that is; and every pinned chain. The others are archived. */
export function shelve(grouped: readonly Chain[], selected: string | null): Shelved {
  const group = (chain: Chain) => `${chain.latest.kind} ${String(chain.latest.size)}`;
  const recentOf = (key: string) => {
    const members = grouped.filter((chain) => group(chain) === key);
    const latest = members.slice(0, RECENT_CHAINS);
    const success = latest.some(successful) ? [] : members.filter(successful).slice(0, 1);
    return [...latest, ...success];
  };
  const kept = new Set([...new Set(grouped.map(group))].flatMap(recentOf));
  const shows = (chain: Chain) => kept.has(chain) || pinned(chain, selected);
  return {
    shown: grouped.filter(shows),
    archived: grouped.filter((chain) => !shows(chain)),
  };
}

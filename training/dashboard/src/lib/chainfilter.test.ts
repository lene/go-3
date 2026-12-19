import { describe, expect, it } from "vitest";
import {
  ALL_CHAINS,
  filterChains,
  archivedHint,
  matches,
  outcomeChoices,
  visibleChains,
} from "./chainfilter";
import { chains, shelve } from "./chains";
import { cloudRun, relaunch } from "./fixtures";
import type { Run } from "./types";

function run(id: string, changes: Partial<Run> = {}): Run {
  return cloudRun({ run_id: id, relaunch: relaunch({ used: 0 }), ...changes });
}

const RUNS = [
  run("7-reclaimed", { size: 7, outcome: "reclaimed", running: false }),
  run("7-done", { size: 7, outcome: "done", running: false }),
  run("9-reclaimed", { size: 9, outcome: "reclaimed", running: false }),
  run("9-running", { size: 9 }),
];

const ids = (grouped: readonly { latest: Run }[]) => grouped.map((chain) => chain.latest.run_id);

describe("chain filter", () => {
  it("keeps every chain with no size and no outcome chosen", () => {
    expect(ids(filterChains(chains(RUNS), ALL_CHAINS))).toEqual(ids(chains(RUNS)));
  });

  it("keeps only the chains of size 7 whose latest run was reclaimed", () => {
    const filter = { size: 7, outcome: "reclaimed" } as const;
    expect(ids(filterChains(chains(RUNS), filter))).toEqual(["7-reclaimed"]);
    expect(ids(filterChains(chains(RUNS), { size: 7, outcome: null }))).toEqual([
      "7-reclaimed",
      "7-done",
    ]);
    expect(ids(filterChains(chains(RUNS), { size: null, outcome: "reclaimed" }))).toEqual([
      "7-reclaimed",
      "9-reclaimed",
    ]);
  });

  it("goes by a relaunch chain's latest run, not its earlier ones", () => {
    const first = "20261210T080000Z-7-be4b25e";
    const second = "20261210T120000Z-7-be4b25e";
    const grouped = chains([
      run(second, { size: 7, relaunch: relaunch({ used: 1, parent: first }) }),
      run(first, {
        size: 7,
        outcome: "reclaimed",
        running: false,
        relaunch: relaunch({ used: 0, relaunched_as: second }),
      }),
    ]);
    expect(filterChains(grouped, { size: 7, outcome: "reclaimed" })).toEqual([]);
    expect(matches(grouped[0], { size: 7, outcome: "running" })).toBe(true);
  });

  it("shelves the chains first, then narrows the shown and the archived ones", () => {
    // one kind and size, newest first: A done and B reclaimed show, C reclaimed is archived
    const grouped = chains([
      run("A", { size: 7, outcome: "done", running: false }),
      run("B", { size: 7, outcome: "reclaimed", running: false }),
      run("C", { size: 7, outcome: "reclaimed", running: false }),
    ]);
    const reclaimed = visibleChains(grouped, null, { size: null, outcome: "reclaimed" });
    expect([ids(reclaimed.shown), ids(reclaimed.archived)]).toEqual([["B"], ["C"]]);
    expect(visibleChains(grouped, null, ALL_CHAINS)).toEqual(shelve(grouped, null));
  });

  it("narrows the chains that always show too", () => {
    const visible = visibleChains(chains(RUNS), null, { size: 7, outcome: null });
    expect(ids(visible.shown)).toEqual(["7-reclaimed", "7-done"]);
  });

  it("hints at the matching chains that are all archived", () => {
    const grouped = chains([
      run("A", { size: 7, outcome: "done", running: false }),
      run("B", { size: 7, outcome: "done", running: false }),
      run("C", { size: 7, outcome: "reclaimed", running: false }),
      run("D", { size: 7, outcome: "reclaimed", running: false }),
    ]);
    const reclaimed = { size: null, outcome: "reclaimed" } as const;
    const visible = visibleChains(grouped, null, reclaimed);
    expect(archivedHint(visible, reclaimed)).toBe("2 matching chains are archived");
    const one = { shown: [], archived: visible.archived.slice(0, 1) };
    expect(archivedHint(one, reclaimed)).toBe("1 matching chain is archived");
    expect(archivedHint(visibleChains(grouped, null, ALL_CHAINS), ALL_CHAINS)).toBeNull();
    const done = { size: null, outcome: "done" } as const;
    expect(archivedHint(visibleChains(grouped, null, done), done)).toBeNull();
    expect(archivedHint({ shown: [], archived: [] }, reclaimed)).toBeNull();
  });

  it("leaves none of a size that has no run", () => {
    expect(filterChains(chains(RUNS), { size: 5, outcome: null })).toEqual([]);
  });

  it("offers the outcomes of the latest runs, and keeps the one chosen", () => {
    const grouped = chains(RUNS);
    expect(outcomeChoices(grouped, null)).toEqual(["done", "reclaimed", "running"]);
    expect(outcomeChoices(grouped, "failed")).toEqual(["done", "failed", "reclaimed", "running"]);
  });
});

import { describe, expect, it } from "vitest";
import {
  ALL_CHAINS,
  filterChains,
  filterShelved,
  matches,
  outcomeChoices,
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

  it("narrows the shown and the archived chains alike", () => {
    const grouped = chains(RUNS);
    const shelved = { shown: grouped.slice(0, 2), archived: grouped.slice(2) };
    const reclaimed = filterShelved(shelved, { size: null, outcome: "reclaimed" });
    expect([ids(reclaimed.shown), ids(reclaimed.archived)]).toEqual([
      ["7-reclaimed"],
      ["9-reclaimed"],
    ]);
    const all = filterShelved(shelve(grouped, null), ALL_CHAINS);
    expect(all).toEqual(shelve(grouped, null));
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

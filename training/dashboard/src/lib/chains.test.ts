import { describe, expect, it } from "vitest";
import { attemptText, chains, earlierAttemptText, hidingChain, shelve } from "./chains";
import { cloudRun, relaunch } from "./fixtures";
import { NONE } from "./format";
import type { Run } from "./types";

const FIRST = "20261210T080000Z-9-be4b25e";
const SECOND = "20261210T120000Z-9-be4b25e";
const THIRD = "20261210T160000Z-9-be4b25e";

/** A run relaunched twice, as the API lists it: newest first, with another run in between. */
function relaunchedTwice() {
  const link = (id: string, parent: string | null, next: string | null, used: number) =>
    cloudRun({
      run_id: id,
      outcome: next ? "reclaimed" : "running",
      relaunch: relaunch({ allowed: 2, used, parent, relaunched_as: next }),
    });
  return [
    link(THIRD, SECOND, null, 2),
    cloudRun({ run_id: "20261210T140000Z-7-abcdef0", size: 7, relaunch: relaunch({ used: 0 }) }),
    link(SECOND, FIRST, THIRD, 1),
    link(FIRST, null, SECOND, 0),
  ];
}

describe("chains", () => {
  it("shows a run relaunched twice as one chain of its latest run, attempt 3 of 3", () => {
    const [chain, other] = chains(relaunchedTwice());
    expect(chain.latest.run_id).toBe(THIRD);
    expect(chain.earlier.map((run) => run.run_id)).toEqual([SECOND, FIRST]);
    expect(chain.key).toBe(FIRST);
    expect(attemptText(chain)).toBe("attempt 3 of 3");
    expect(chain.earlier.map((_, index) => earlierAttemptText(chain, index))).toEqual([
      "attempt 2",
      "attempt 1",
    ]);
    expect(other.latest.run_id).toBe("20261210T140000Z-7-abcdef0");
    expect(other.earlier).toEqual([]);
  });

  it("orders the chains by their latest runs, as the API lists them", () => {
    const runs = relaunchedTwice();
    const reordered = [runs[1], runs[0], runs[2], runs[3]];
    expect(chains(reordered).map((chain) => chain.latest.run_id)).toEqual([
      "20261210T140000Z-7-abcdef0",
      THIRD,
    ]);
  });

  it("counts the relaunches used when the earlier runs are not listed", () => {
    const [chain] = chains([cloudRun({ relaunch: relaunch({ allowed: 3, used: 2, parent: "gone" }) })]);
    expect([chain.earlier.length, attemptText(chain)]).toEqual([0, "attempt 3 of 4"]);
  });

  it("counts the relaunches the chain may still use in its attempts", () => {
    const [chain] = chains([cloudRun({ relaunch: relaunch({ allowed: 3, used: 0 }) })]);
    expect(attemptText(chain)).toBe("attempt 1 of 4");
  });

  it("links a chain by either end, and ignores links to runs not listed", () => {
    const only = (changes: Parameters<typeof relaunch>[0], id: string) =>
      cloudRun({ run_id: id, relaunch: relaunch({ allowed: 0, ...changes }) });
    // the later run names its parent, the earlier one does not name it back
    const [chain] = chains([only({ parent: FIRST }, SECOND), only({}, FIRST)]);
    expect([chain.latest.run_id, chain.earlier.length, chain.attempts]).toEqual([SECOND, 1, 2]);
    const [alone] = chains([only({ parent: "gone", relaunched_as: "gone too", used: 0 }, THIRD)]);
    expect([alone.attempt, alone.earlier]).toEqual([1, []]);
  });

  it("gives a local run a chain of its own, without attempts", () => {
    const local = cloudRun({ kind: "local", relaunch: undefined });
    const [chain] = chains([local]);
    expect([chain.attempt, chain.attempts]).toEqual([1, 1]);
    expect(attemptText(chain)).toBe(NONE);
  });

  it("finds the chain that hides a run under its latest one", () => {
    const grouped = chains(relaunchedTwice());
    expect(hidingChain(grouped, SECOND)?.key).toBe(FIRST);
    expect(hidingChain(grouped, THIRD)).toBeUndefined();
    expect(hidingChain(grouped, null)).toBeUndefined();
  });
});

describe("shelve", () => {
  // the id of a run started at `hour` on 2026-12-10, newest first in the lists below
  const runId = (hour: number) => `20261210T${String(hour).padStart(2, "0")}0000Z-9-be4b25e`;
  const hour = (run: Run) => run.run_id.slice(9, 11);
  // an ended run, started at `hour`
  const ended = (at: number, outcome: Run["outcome"], changes: Partial<Run> = {}) =>
    cloudRun({
      run_id: runId(at),
      outcome,
      running: false,
      relaunch: relaunch({ used: 0 }),
      ...changes,
    });
  const ids = (list: { latest: Run }[]) => list.map((chain) => hour(chain.latest));

  it("shows the two latest chains of a size and archives the older ones", () => {
    const runs = [ended(20, "done"), ended(18, "failed"), ended(16, "done"), ended(14, "failed")];
    const { shown, archived } = shelve(chains(runs), null);
    expect([ids(shown), ids(archived)]).toEqual([
      ["20", "18"],
      ["16", "14"],
    ]);
  });

  it("adds the latest successful chain if neither of the two latest is, not stopped ones", () => {
    const runs = [
      ended(20, "failed"),
      ended(18, "stopped"),
      ended(16, "reclaimed"),
      ended(14, "done"),
      ended(12, "done"),
    ];
    expect(ids(shelve(chains(runs), null).shown)).toEqual(["20", "18", "14"]);
  });

  it("counts each kind and each size on its own", () => {
    const runs = [
      ended(20, "done"),
      ended(19, "done", { kind: "local", relaunch: undefined }),
      ended(18, "done", { size: 7 }),
      ended(17, "done"),
      ended(16, "done", { kind: "local", relaunch: undefined }),
      ended(15, "done", { size: 7 }),
      ended(14, "done"),
      ended(13, "done", { size: null }),
    ];
    const { shown, archived } = shelve(chains(runs), null);
    expect(ids(shown)).toEqual(["20", "19", "18", "17", "16", "15", "13"]);
    expect(ids(archived)).toEqual(["14"]);
  });

  it("shows a running, a relaunching and a selected chain whatever its age", () => {
    const runs = [
      ended(20, "done"),
      ended(18, "done"),
      ended(16, "running", { running: true }),
      ended(14, "reclaimed", { relaunch: relaunch({ used: 0, pending: true }) }),
      ended(12, "failed"),
      ended(10, "failed"),
    ];
    const selected = runs[4].run_id;
    const { shown, archived } = shelve(chains(runs), selected);
    expect([ids(shown), ids(archived)]).toEqual([["20", "18", "16", "14", "12"], ["10"]]);
  });

  it("shows an old chain whose earlier run is selected", () => {
    const runs = [
      ended(20, "done"),
      ended(18, "done"),
      ended(16, "failed", { relaunch: relaunch({ used: 1, parent: runId(14) }) }),
      ended(14, "reclaimed", { relaunch: relaunch({ used: 0, relaunched_as: runId(16) }) }),
    ];
    expect(ids(shelve(chains(runs), null).archived)).toEqual(["16"]);
    expect(ids(shelve(chains(runs), runId(14)).shown)).toEqual(["20", "18", "16"]);
  });

  it("counts a booting or an older running chain as the successful one", () => {
    const booting = [
      ended(20, "failed"),
      ended(18, "booting", { running: true }),
      ended(16, "done"),
    ];
    expect(ids(shelve(chains(booting), null).shown)).toEqual(["20", "18"]);
    const older = [
      ended(20, "failed"),
      ended(18, "failed"),
      ended(16, "running", { running: true }),
      ended(14, "done"),
    ];
    expect(ids(shelve(chains(older), null).shown)).toEqual(["20", "18", "16"]);
  });

  it("archives nothing of a size with one chain or none", () => {
    expect(shelve(chains([ended(20, "failed")]), null)).toEqual({
      shown: chains([ended(20, "failed")]),
      archived: [],
    });
    expect(shelve([], null)).toEqual({ shown: [], archived: [] });
  });
});

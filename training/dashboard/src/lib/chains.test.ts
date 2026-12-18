import { describe, expect, it } from "vitest";
import { attemptText, chains, earlierAttemptText, hidingChain } from "./chains";
import { cloudRun, relaunch } from "./fixtures";
import { NONE } from "./format";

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

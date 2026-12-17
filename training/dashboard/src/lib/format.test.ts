import { describe, expect, it } from "vitest";
import { cloudRun, plan, relaunch, waitingJob } from "./fixtures";
import {
  NONE,
  canCancel,
  canStop,
  confirmText,
  planCommit,
  duration,
  isActive,
  launchProblem,
  monthFigures,
  price,
  progress,
  relaunchCountProblem,
  relaunchStatus,
  relaunches,
  stage,
  time,
  usd,
} from "./format";
import type { Job } from "./types";

describe("format", () => {
  it("gives durations in hours and minutes", () => {
    expect(duration(6 * 3600 + 12 * 60 + 59)).toBe("6 h 12 m");
    expect(duration(40 * 60)).toBe("0 h 40 m");
    expect(duration(null)).toBe(NONE);
    expect(duration(-1)).toBe(NONE);
  });

  it("gives costs and prices in USD", () => {
    expect(usd(0.4123)).toBe("0.41 USD");
    expect(usd(null)).toBe(NONE);
    expect(usd(undefined)).toBe(NONE);
    expect(price(0.0612)).toBe("0.0612 USD/h");
  });

  it("gives the month's reserved, settled and remaining figures", () => {
    // reserved 2.0, reclaimed at a cost of 0.30; a 1.0 run still running
    const month = {
      month: "2026-12",
      reserved_usd: 3,
      settled_usd: 0.3,
      counted_usd: 1.3,
      remaining_usd: 28.7,
      month_limit_usd: 30,
      run_limit_usd: 10,
    };
    expect(monthFigures(month)).toBe(
      "3.00 USD reserved, 0.30 USD settled; 28.70 USD of 30.00 USD remaining",
    );
  });

  it("gives games and epochs of a step", () => {
    expect(progress({ done: 60, total: 100, unit: "games" })).toBe("60 of 100");
    expect(progress({ done: 3, total: 10, unit: "epochs" })).toBe("3 of 10 epochs");
    expect(progress(null)).toBe(NONE);
  });

  it("gives times in UTC", () => {
    expect(time("2026-12-10T08:00:00Z")).toBe("2026-12-10 08:00 UTC");
    expect(time("soon")).toBe("soon");
    expect(time(null)).toBe(NONE);
  });

  it("gives the relaunches of a cloud run only", () => {
    expect(relaunches(cloudRun())).toBe("1 of 3");
    expect(relaunches(cloudRun({ kind: "local", relaunch: undefined }))).toBe(NONE);
  });

  it("names the stage, or why there is none", () => {
    expect(stage(cloudRun())).toBe("match of candidate 2, attempt 1");
    expect(stage(cloudRun({ stage: null, outcome: "booting" }))).toBe("booting");
    expect(stage(cloudRun({ stage: null }))).toBe("setting up");
    expect(stage(cloudRun({ stage: null, outcome: "failed", running: false }))).toBe(NONE);
  });
});

describe("relaunch status", () => {
  it("says nothing of a run that is not relaunched", () => {
    expect(relaunchStatus(undefined)).toBeNull();
    expect(relaunchStatus(relaunch())).toBeNull();
  });

  it("names the run it relaunched", () => {
    expect(relaunchStatus(relaunch({ relaunched_as: "x" }))).toBe("relaunched as x");
    expect(relaunchStatus(relaunch({ pending: true }))).toBe("relaunching");
  });

  it("shows the tries without capacity and the giving up", () => {
    const retrying = relaunch({
      tries: 2,
      next_try: "2026-12-10T14:20:00Z",
      last_error: "every launch failed",
    });
    expect(relaunchStatus(retrying)).toBe(
      "retrying at 2026-12-10 14:20 UTC, try 2 of 9 failed: every launch failed",
    );
    expect(relaunchStatus(relaunch({ tries: 9, gave_up: true }))).toBe("gave up after 9 tries");
  });
});

describe("actions", () => {
  it("stops a running run, and a local one once", () => {
    expect(canStop(cloudRun())).toBe(true);
    expect(canStop(cloudRun({ running: false, outcome: "done" }))).toBe(false);
    expect(canStop(cloudRun({ stop_requested_at: "2026-12-10T09:00:00Z" }))).toBe(true);
    const local = cloudRun({ kind: "local", stop_requested_at: "2026-12-10T09:00:00Z" });
    expect(canStop(local)).toBe(false);
  });

  it("knows the jobs that still go on", () => {
    const job = (state: Job["state"]): Job => ({
      job_id: "j",
      kind: "launch",
      description: "d",
      state,
      lines: [],
      run_id: null,
      error: null,
    });
    expect(["queued", "running", "done", "failed"].map((s) => isActive(job(s as Job["state"]))))
      .toEqual([true, true, false, false]);
    // a queued launch can wait for hours: the page does not poll for it
    expect(isActive(waitingJob())).toBe(false);
  });

  it("cancels a launch of the bucket's queue only", () => {
    expect(canCancel(waitingJob())).toBe(true);
    expect(canCancel(waitingJob({ state: "running" }))).toBe(false);
    expect(canCancel(waitingJob({ queue_id: undefined }))).toBe(false);
  });

  it("says whether confirming launches or queues", () => {
    expect(confirmText(plan())).toBe("confirm: reserve 3.61 USD and launch");
    const busy = plan({ queued_behind: "training host i-0123 (run r) is running" });
    expect(confirmText(busy)).toBe("confirm: queue, to reserve at most 3.61 USD at its start");
  });

  it("names the commit a plan runs: master at its start if queued without one", () => {
    const commit = "commit be4b25ed802f53f3eea454563710d0b0bb6a0efc";
    expect(planCommit(plan())).toBe(commit);
    const busy = plan({ queued_behind: "training host i-0123 (run r) is running" });
    expect(planCommit(busy)).toBe("master at its start");
    expect(planCommit({ ...busy, commit_given: true })).toBe(commit);
  });

  it("refuses a launch form that is not valid", () => {
    expect(launchProblem(9, 18, 3)).toBeNull();
    expect(launchProblem(6, 18, 3)).toMatch(/size/);
    expect(launchProblem(9, 0, 3)).toMatch(/hours/);
    expect(launchProblem(9, Number.NaN, 3)).toMatch(/hours/);
    expect(launchProblem(9, 1, 1.5)).toMatch(/relaunches/);
    expect(launchProblem(9, 1, -1)).toMatch(/relaunches/);
    expect(launchProblem(9, 1, 21)).toMatch(/from 0 to 20/);
    expect(relaunchCountProblem(3, 3)).toBeNull();
    expect(relaunchCountProblem(4, 3)).toMatch(/from 0 to 3/);
  });
});

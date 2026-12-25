import { describe, expect, it } from "vitest";
import { cloudRun, plan, relaunch, waitingJob } from "./fixtures";
import {
  NONE,
  bidProblem,
  bidText,
  gpuLabel,
  hostLine,
  hostText,
  canCancel,
  canStop,
  confirmText,
  deadlineText,
  localMinute,
  planCommit,
  planSource,
  plural,
  queuedStartText,
  duration,
  isActive,
  launchForm,
  launchProblem,
  monthLines,
  outcomeClass,
  price,
  progress,
  relaunchCountProblem,
  relaunchStatus,
  runLabel,
  runTooltip,
  score,
  stage,
  stageEta,
  time,
  usd,
} from "./format";
import type { Job, Run } from "./types";

describe("format", () => {
  it("gives each outcome a class without spaces", () => {
    expect(outcomeClass("failed")).toBe("outcome-failed");
    expect(outcomeClass("exceeded rejections")).toBe("outcome-exceeded-rejections");
  });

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

  it("tells in a run's tooltip when it started and its step ends, at the step's pace", () => {
    // 60 of 100 games in the 30 minutes since 12:00: the other 40 take 20 minutes
    const now = new Date("2026-12-10T12:30:00Z");
    expect(runTooltip(cloudRun(), now)).toBe(
      [
        "started 2026-12-10 08:00 UTC",
        "match of candidate 2, attempt 1: since 2026-12-10 12:00 UTC",
        "match of candidate 2, attempt 1: ends about 2026-12-10 12:50 UTC (an estimate)",
      ].join("\n"),
    );
  });

  it("gives no end of a step without progress, a start time or a run", () => {
    const now = new Date("2026-12-10T12:30:00Z");
    const none = (changes: Partial<Run>) => stageEta(cloudRun(changes), now);
    expect(none({ progress: { done: 0, total: 100, unit: "games" } })).toBeNull();
    expect(none({ progress: { done: 100, total: 100, unit: "games" } })).toBeNull();
    expect(none({ progress: null })).toBeNull();
    expect(none({ stage_started: null })).toBeNull();
    expect(none({ stage_started: "2026-12-10T13:00:00Z" })).toBeNull();
    expect(none({ running: false })).toBeNull();
  });

  it("gives the start and the end of an ended run", () => {
    const ended = cloudRun({ running: false, outcome: "done", ended: "2026-12-10T14:12:00Z" });
    expect(runTooltip(ended, new Date("2026-12-11T00:00:00Z"))).toBe(
      "started 2026-12-10 08:00 UTC\nended 2026-12-10 14:12 UTC",
    );
  });

  it("gives the month's budget as spent, held, used and left", () => {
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
    expect(monthLines(month)).toEqual([
      "spent by ended runs: 0.30 USD",
      "held for runs not ended yet: 1.00 USD",
      "used: 1.30 USD of the limit of 30.00 USD",
      "left: 28.70 USD",
    ]);
  });

  it("gives the placement score of an offer out of 10, or none", () => {
    expect(score(9)).toBe("9 of 10");
    expect(score(null)).toBe(NONE);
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

  it("names the stage, or why there is none", () => {
    expect(stage(cloudRun())).toBe("match of candidate 2, attempt 1");
    expect(stage(cloudRun({ stage: null, outcome: "booting" }))).toBe("booting");
    expect(stage(cloudRun({ stage: null }))).toBe("setting up");
    expect(stage(cloudRun({ stage: null, outcome: "failed", running: false }))).toBe(NONE);
    expect(stage(cloudRun({ stage: null, outcome: "waiting" }))).toBe("waiting for a host");
  });
});

describe("the host of a run", () => {
  const group = { group: "go3d-training-x", zone: null, instance_type: null };

  it("names the type, the zone, the instance and its state", () => {
    expect(hostLine(cloudRun())).toBe("g4dn.xlarge in eu-west-3a, i-0123 (running)");
    const ended = cloudRun({ zone: null, instance_id: null, host_state: null });
    expect(hostLine(ended)).toBe("g4dn.xlarge in eu-west-3");
  });

  it("counts the hosts of a group", () => {
    const second = cloudRun({ ...group, instance_type: "g6.xlarge", hosts: 2 });
    expect(hostLine(second)).toBe("host 2 of 4: g6.xlarge in eu-west-3, i-0123 (running)");
    // a host that boots has not written to the log, which counts the hosts
    const booting = cloudRun({ ...group, outcome: "booting", hosts: 1 });
    expect(hostLine(booting)).toBe("host 2 of 4: any type in eu-west-3, i-0123 (running)");
  });

  it("says that a group waits for a host", () => {
    const waiting = cloudRun({ ...group, outcome: "waiting", hosts: 1, instance_id: null });
    expect(hostLine(waiting)).toBe("waiting for host 2 of 4 in eu-west-3");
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

  it("says why a run with nothing left to do is not relaunched", () => {
    const done = relaunch({ gave_up: true, last_error: "the 2 promotions are done" });
    expect(relaunchStatus(done)).toBe("not relaunched: the 2 promotions are done");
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
    // the dearest offer shown, not the first one
    expect(confirmText({ ...busy, highest_reservation_usd: 7.12 })).toBe(
      "confirm: queue, to reserve at most 7.12 USD at its start",
    );
  });

  it("names the commit a plan runs: master at its start if queued without one", () => {
    const commit = "commit be4b25ed802f53f3eea454563710d0b0bb6a0efc";
    expect(planCommit(plan())).toBe(commit);
    const busy = plan({ queued_behind: "training host i-0123 (run r) is running" });
    expect(planCommit(busy)).toBe("master at its start");
    expect(planCommit({ ...busy, commit_given: true })).toBe(commit);
    expect(planCommit({ ...busy, branch: "feat/x" })).toBe("feat/x at its start");
  });

  it("counts with the noun's plural", () => {
    expect(plural(1, "run")).toBe("1 run");
    expect(plural(0, "run")).toBe("0 runs");
    expect(plural(4, "line")).toBe("4 lines");
  });

  it("names where a plan's commit comes from", () => {
    const commit = "be4b25ed802f53f3eea454563710d0b0bb6a0efc";
    expect(planSource(plan())).toBe(`commit ${commit}, the head of master on GitHub now`);
    expect(planSource(plan({ branch: "feat/x" }))).toBe(
      `commit ${commit}, the head of feat/x on GitHub now`,
    );
    expect(planSource(plan({ commit_given: true }))).toBe(`commit ${commit}, as given`);
  });

  it("names the spot bid of a plan, and how a queued one starts with it", () => {
    expect(bidText(plan())).toBeNull();
    const bid = plan({ max_price_usd: 0.65 });
    expect(bidText(bid)).toMatch(/^Spot bid 0\.6500 USD\/h: only the offers at or below it/);
    expect(bidText(bid)).toMatch(/relaunch after a spot reclaim keeps it/);
    expect(queuedStartText(plan())).toBe(
      "only on offers that reserve at most 3.61 USD and still fit the limits",
    );
    expect(queuedStartText(plan({ highest_reservation_usd: 7.12 }))).toBe(
      "only on offers that reserve at most 7.12 USD and still fit the limits",
    );
    expect(queuedStartText(bid)).toBe(
      "on the offers at or below the bid of 0.6500 USD/h, if it still fits the limits",
    );
  });

  it("labels a GPU with its cheapest price and best placement score", () => {
    const survey = {
      offers: [],
      gpus: { L4: { price_usd: 0.1034, score: 2 }, T4: { price_usd: 0.0634, score: null } },
      excluded_by_errors: [],
      no_scores: null,
      surveyed_at: null,
      error: null,
    };
    expect(gpuLabel("L4", survey)).toBe("L4, from 0.1034 USD/h, score 2 of 10");
    expect(gpuLabel("T4", survey)).toBe("T4, from 0.0634 USD/h, score —");
    expect(gpuLabel("A10G", survey)).toBe("A10G");
    expect(gpuLabel("L4", null)).toBe("L4");
    expect(gpuLabel("L4", { ...survey, gpus: undefined })).toBe("L4");
  });

  it("names the GPU of a plan that chose one", () => {
    expect(hostText(plan())).toBeNull();
    expect(hostText(plan({ host_choice: null }))).toBeNull();
    expect(hostText(plan({ host_choice: "L4" }))).toBe(
      "Only L4 hosts, here and in the relaunches after a spot reclaim.",
    );
  });

  it("sends the spot bid as max_price_usd, and leaves it out when empty", () => {
    const fields = { commit: "", size: 9, hours: 18, loop_args: "--promotions 1", relaunches: 3 };
    expect(launchForm(fields, "")).toEqual(fields);
    expect(launchForm(fields, "  ")).not.toHaveProperty("max_price_usd");
    expect(launchForm(fields, "0.65")).toEqual({ ...fields, max_price_usd: 0.65 });
    expect(launchForm(fields, " 0.654321 ").max_price_usd).toBe(0.654321);
    // a decimal comma, as a German numeric keypad types it
    expect(bidProblem("0,65")).toBeNull();
    expect(launchForm(fields, "0,65")).toEqual({ ...fields, max_price_usd: 0.65 });
  });

  it("refuses a spot bid that is no number above 0", () => {
    expect(bidProblem("")).toBeNull();
    expect(bidProblem("0.65")).toBeNull();
    for (const bid of ["abc", "0", "-1", "nan", "Infinity", "0,6,5"]) {
      expect(bidProblem(bid)).toBe("the spot bid must be a number above 0");
    }
  });

  it("refuses a launch form that is not valid", () => {
    expect(launchProblem(18, 3)).toBeNull();
    expect(launchProblem(0, 3)).toMatch(/hours/);
    expect(launchProblem(Number.NaN, 3)).toMatch(/hours/);
    expect(launchProblem(1, 1.5)).toMatch(/relaunches/);
    expect(launchProblem(1, -1)).toMatch(/relaunches/);
    expect(launchProblem(1, 21)).toMatch(/from 0 to 20/);
    expect(relaunchCountProblem(3, 3)).toBeNull();
    expect(relaunchCountProblem(4, 3)).toMatch(/from 0 to 3/);
  });

  it("labels a run by its start, size and commit", () => {
    expect(runLabel(cloudRun())).toBe("12-10 08:00 · 9 · be4b25e");
    expect(runLabel(cloudRun({ kind: "local", commit: null, size: 5 }))).toBe(
      "12-10 08:00 · 5 · local",
    );
    expect(runLabel(cloudRun({ commit: null, size: null }))).toBe("12-10 08:00 · ? · ?");
    expect(runLabel(cloudRun({ started: null }))).toBe("20261210T080000Z-9-be4b25e");
  });
});

describe("deadline", () => {
  const now = new Date("2026-12-19T09:30:00Z");

  it("is the local time the hours after now for a launch confirmed now", () => {
    expect(deadlineText(plan({ hours: 28 }), now, "UTC")).toBe(
      "about Sun 12-20 13:30 if confirmed now",
    );
    expect(deadlineText(plan({ hours: 28 }), now, "Europe/Berlin")).toBe(
      "about Sun 12-20 14:30 if confirmed now",
    );
    expect(deadlineText(plan({ hours: 0.5 }), now, "UTC")).toBe(
      "about Sat 12-19 10:00 if confirmed now",
    );
  });

  it("is the hours after it starts for a queued launch", () => {
    const queued = plan({ hours: 28, queued_behind: "20261219T080000Z-9-be4b25e" });
    expect(deadlineText(queued, now, "UTC")).toBe("28 h after it starts");
  });

  it("shows a time as the viewer's local weekday, date and minute", () => {
    expect(localMinute(new Date("2026-12-31T23:59:59Z"), "UTC")).toBe("Thu 12-31 23:59");
  });
});

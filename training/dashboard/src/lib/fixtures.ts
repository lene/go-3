// Runs as the API gives them, for the tests.

import type { Relaunch, Run } from "./types";

export function cloudRun(changes: Partial<Run> = {}): Run {
  return {
    run_id: "20261210T080000Z-9-be4b25e",
    kind: "cloud",
    size: 9,
    outcome: "running",
    running: true,
    stage: "match of candidate 2, attempt 1",
    progress: { done: 60, total: 100, unit: "games" },
    started: "2026-12-10T08:00:00Z",
    ended: null,
    elapsed_seconds: 6 * 3600 + 12 * 60,
    end_line: null,
    match_result: null,
    cost_usd: 0.41,
    region: "eu-west-3",
    instance_type: "g4dn.xlarge",
    commit: "be4b25ed802f53f3eea454563710d0b0bb6a0efc",
    hours: 18,
    loop_args: ["--size", "9", "--promotions", "1"],
    deadline: "2026-12-11T02:00:00Z",
    reserved_usd: 1.4,
    host_state: "running",
    instance_id: "i-0123",
    stop_requested: false,
    stop_requested_at: null,
    stop_note: null,
    pid: null,
    relaunch: relaunch(),
    ...changes,
  };
}

export function relaunch(changes: Partial<Relaunch> = {}): Relaunch {
  return {
    allowed: 3,
    used: 1,
    tries: 0,
    max_tries: 9,
    next_try: null,
    last_error: null,
    gave_up: false,
    relaunched_as: null,
    parent: null,
    pending: false,
    ...changes,
  };
}

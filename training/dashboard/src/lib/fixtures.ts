// Runs, generations and test matches as the API gives them, for the tests.

import type {
  GenerationRow,
  SeriesView,
  Job,
  LoopOption,
  SizeGenerations,
  MatchSummary,
  Plan,
  Relaunch,
  Run,
  TestJob,
  TestLine,
  TrainingSummary,
} from "./types";

export function cloudRun(changes: Partial<Run> = {}): Run {
  return {
    run_id: "20261210T080000Z-9-be4b25e",
    kind: "cloud",
    size: 9,
    outcome: "running",
    running: true,
    stage: "match of candidate 2, attempt 1",
    progress: { done: 60, total: 100, unit: "games" },
    stage_started: "2026-12-10T12:00:00Z",
    started: "2026-12-10T08:00:00Z",
    ended: null,
    elapsed_seconds: 6 * 3600 + 12 * 60,
    end_line: null,
    match_result: null,
    cost_usd: 0.41,
    region: "eu-west-3",
    zone: "eu-west-3a",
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
    final: false,
    settled: false,
    group: null,
    hosts: 1,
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

export function matchSummary(changes: Partial<MatchSummary> = {}): MatchSummary {
  return {
    generation: 2,
    opponent: 1,
    attempt: 2,
    games: 100,
    simulations: 200,
    threshold: 55,
    komi: 5.5,
    candidate_wins: 60,
    candidate_wins_as_black: 31,
    candidate_wins_as_white: 29,
    promoted: true,
    finished: "2026-12-12T08:00:00Z",
    ...changes,
  };
}

export function trainingSummary(changes: Partial<TrainingSummary> = {}): TrainingSummary {
  return {
    epochs: 2,
    final_loss: { policy: 3.9, value: 0.7, total: 4.6 },
    policy_gain: 0.5,
    value_gain: 0.25,
    records: 400,
    samples: 42000,
    record_generations: [0, 1],
    old_komi: 4.5,
    new_komi: 5.5,
    duration_seconds: 120,
    ...changes,
  };
}

export function testLine(changes: Partial<TestLine> = {}): TestLine {
  return {
    size: 9,
    player: 2,
    opponent: { strategy: "closestToCenter" },
    games: 10,
    simulations: 200,
    seed: 1,
    komi: 5.5,
    wins: 7,
    wins_as_black: 4,
    wins_as_white: 3,
    played: "engine",
    game_ids: [],
    duration_seconds: 60,
    finished: "2026-12-15T10:00:00Z",
    ...changes,
  };
}

export function generationRow(changes: Partial<GenerationRow> = {}): GenerationRow {
  return {
    generation: 2,
    local: true,
    bucket: true,
    promotion: matchSummary(),
    rejections: [matchSummary({ attempt: 1, candidate_wins: 50, promoted: false })],
    training: trainingSummary(),
    komi: 5.5,
    rating: 120,
    bot_win_rate: 0.7,
    tests: [testLine()],
    ...changes,
  };
}

export function seriesView(changes: Partial<SeriesView> = {}): SeriesView {
  return {
    bots: ["closestToCenter", "onStarPoints", "prioritiseCapture"],
    games: 10,
    simulations: 100,
    saturation: 0.9,
    saturated: false,
    offer: null,
    ...changes,
  };
}

export function sizeGenerations(changes: Partial<SizeGenerations> = {}): SizeGenerations {
  return {
    size: 11,
    generations: [],
    bots: [],
    tests: [],
    series: seriesView(),
    generation_zero: { local: false, bucket: false },
    ...changes,
  };
}

/** The creation of a size's generation 0 in the dashboard's job list. */
export function generationZeroJob(changes: Partial<Job> = {}): Job {
  return {
    job_id: "fedcba9876543210",
    kind: "generation 0",
    description: "create generation 0 of size 11",
    state: "running",
    lines: [],
    run_id: null,
    error: null,
    size: 11,
    ...changes,
  };
}

export function plan(changes: Partial<Plan> = {}): Plan {
  return {
    plan_id: "p",
    expires: "2026-12-10T08:10:00Z",
    commit: "be4b25ed802f53f3eea454563710d0b0bb6a0efc",
    commit_given: false,
    branch: "master",
    size: 9,
    hours: 18,
    loop_args: ["--size", "9", "--promotions", "1"],
    relaunches: 3,
    max_price_usd: null,
    offers: [],
    reservation: {
      usd: 3.61,
      hours: 18 + 1 / 6,
      max_price_usd: 0.18,
      overhead_usd_per_hour: 0.016,
      description: "3.61 USD",
    },
    month: { counted_usd: 1, after_usd: 4.61, limit_usd: 30 },
    run_limit_usd: 10,
    queued_behind: null,
    lines: [],
    ...changes,
  };
}

/** A launch that waits in the bucket's queue. */
export function waitingJob(changes: Partial<Job> = {}): Job {
  return {
    job_id: "0123456789abcdef",
    kind: "launch",
    description: "queued launch of size 9 for 18 h (master at its start)",
    state: "waiting",
    lines: [
      "when queued, it waited for training host i-0123 (g4dn.xlarge in eu-west-3, run r) is running",
    ],
    run_id: null,
    error: null,
    size: 9,
    queued_at: "2026-12-10T08:00:00Z",
    queue_id: "0123456789abcdef",
    reserved_usd: 3.61,
    ...changes,
  };
}

export function testJob(changes: Partial<TestJob> = {}): TestJob {
  return {
    job_id: "0123456789abcdef",
    kind: "test",
    description: "generation 2 of size 9 against the bot closestToCenter",
    state: "running",
    lines: [],
    run_id: null,
    error: null,
    request: null,
    result: null,
    games: [],
    ...changes,
  };
}

/** The loop options of the defaults, as the dashboard gives them (`dashboard.loop_options`). */
export function loopOptions(): LoopOption[] {
  const option = (name: string, value: number | null, help: string): LoopOption => ({
    name,
    option: `--${name.replaceAll("_", "-")}`,
    default: value,
    help,
  });
  return [
    option("promotions", null, "1 or more"),
    option(
      "max_rejections",
      5,
      "give up once a candidate has this many rejections, also of earlier runs",
    ),
    option("selfplay_games", 200, "games of a self-play batch; keep it the same across runs"),
    option(
      "match_games",
      100,
      "games of a promotion match, even: each side is Black in half of them",
    ),
    option("threshold", 55, "a candidate is promoted with more wins than this"),
    option("simulations", 200, "search simulations per move, in self-play and in matches"),
    option("parallel", 32, "games at the same time in the JVM; 1 to reproduce a run on the CPU"),
  ];
}

// The JSON of the training dashboard's API (go3d_training/dashboard.py, runs.py, evaluation.py).

export type Outcome =
  | "waiting"
  | "booting"
  | "running"
  | "done"
  | "stopped"
  | "reclaimed"
  | "failed"
  | "deadline"
  | "exceeded rejections"
  | "stalled";

export interface Progress {
  done: number;
  total: number;
  unit: "games" | "epochs";
}

export interface Relaunch {
  allowed: number;
  used: number;
  tries: number;
  max_tries: number;
  next_try: string | null;
  last_error: string | null;
  gave_up: boolean;
  relaunched_as: string | null;
  parent: string | null;
  pending: boolean;
}

export interface Run {
  run_id: string;
  kind: "cloud" | "local";
  size: number | null;
  outcome: Outcome;
  running: boolean;
  stage: string | null;
  progress: Progress | null;
  // when the current step began; null if the log has no time for it
  stage_started: string | null;
  started: string | null;
  ended: string | null;
  elapsed_seconds: number | null;
  end_line: string | null;
  match_result: string | null;
  cost_usd: number | null;
  region: string | null;
  // the availability zone of a cloud run, which a relaunch after a spot reclaim leaves out
  zone: string | null;
  instance_type: string | null;
  commit: string | null;
  hours: number | null;
  loop_args: string[];
  deadline: string | null;
  reserved_usd: number | null;
  host_state: string | null;
  instance_id: string | null;
  stop_requested: boolean;
  stop_requested_at: string | null;
  stop_note: string | null;
  pid: number | null;
  // a cloud run whose end can no longer change, and one settled in the ledger at its cost
  final: boolean;
  settled: boolean;
  // the Auto Scaling group of a run launched with relaunches, and the hosts its log has so far
  group: string | null;
  hosts: number;
  relaunch?: Relaunch;
}

export interface RunsView {
  now: string;
  note: string;
  runs: Run[];
}

export interface Match {
  generation: number;
  attempt: number;
  candidate_wins: number;
  games: number;
  promoted: boolean;
  finished: string;
}

export interface RunDetail {
  run: Run;
  log: string[];
  matches: Match[];
}

export interface Offer {
  region: string;
  zone: string;
  instance_type: string;
  price_usd: number;
  // AWS's spot placement score of the zone, 1 to 10; offers of one price go by it, best first
  score: number | null;
  vcpus: number;
  memory_gib: number;
  gpu: string;
  gpu_gib: number;
  description: string;
}

export interface Prices {
  offers: Offer[];
  /** Each GPU's cheapest price and best placement score over all offers of the survey; missing
   * from an older dashboard process. */
  gpus?: Record<string, { price_usd: number; score: number | null }>;
  excluded_by_errors: string[];
  // why the offers have no placement scores, if they have none
  no_scores: string | null;
  surveyed_at: string | null;
  error: string | null;
  failed_at?: string;
}

export interface Month {
  month: string;
  // what the month's runs reserved, and what the settled ones cost
  reserved_usd: number;
  settled_usd: number;
  // the figure of the limit check: the settled cost of a settled run, the reservation of others
  counted_usd: number;
  remaining_usd: number;
  month_limit_usd: number;
  run_limit_usd: number;
}

export interface Defaults {
  sizes: number[];
  environment: string;
  note: string;
  max_relaunches: number;
  /** The GPUs a launch may be told to take instead of the cheapest host; missing from an older
   * dashboard process, which the form takes as none. */
  host_choices?: string[];
  strategies: string[];
  max_games: number;
  server_max_games: number;
  max_simulations: number;
  simulations: number;
  /** The loop options of the launch and local forms' fields, --promotions first; missing from
   * a dashboard process older than its page, which the forms take as none. */
  loop_options?: LoopOption[];
}

/** A loop option of the forms (promotion-loop's parser): its LoopOptions name, its command-line
 * option, its default (null for --promotions, which has none) and its help. */
export interface LoopOption {
  name: string;
  option: string;
  default: number | null;
  help: string;
}

export interface LaunchForm {
  /** A commit hash, which overrides the branch; empty for the branch's head. */
  commit: string;
  /** The branch whose head runs, as GitHub has it when the run starts; master if left out. */
  branch?: string;
  size: number;
  hours: number;
  loop_args: string;
  relaunches: number;
  /** The spot bid in USD/h, left out for none: no dearer offer, and the max price of each. */
  max_price_usd?: number;
  /** The GPU to take, such as L4, here and in the relaunches; left out for the cheapest host. */
  host_choice?: string;
}

export interface Plan {
  plan_id: string;
  expires: string;
  commit: string;
  /** Whether the form named the commit; a queued launch without one runs its branch at its start. */
  commit_given: boolean;
  /** The branch whose head a launch without a commit given runs. */
  branch: string;
  size: number;
  hours: number;
  loop_args: string[];
  relaunches: number;
  /** The spot bid in USD/h, rounded down to a hundredth of a cent; null without one. */
  max_price_usd: number | null;
  /** The GPU the launch and its relaunches take; null (or missing from an older dashboard
   * process) for the cheapest host. */
  host_choice?: string | null;
  offers: Offer[];
  reservation: {
    usd: number;
    hours: number;
    max_price_usd: number;
    overhead_usd_per_hour: number;
    description: string;
  };
  /** The highest reservation of the offers, the most a queued launch without a bid may reserve;
   * missing from an older dashboard process, which allows that of the first offer. */
  highest_reservation_usd?: number;
  month: { counted_usd: number; after_usd: number; limit_usd: number };
  run_limit_usd: number;
  /** What the launch waits for if its size is busy: confirming it queues it in the bucket. */
  queued_behind: string | null;
  lines: string[];
}

/** A launch or relaunch of this dashboard, the creation of a size's generation 0, or a launch
 * that waits in the bucket's queue for its size's host to end ("waiting"), which every
 * dashboard shows and can cancel. */
export interface Job {
  job_id: string;
  kind: "launch" | "relaunch" | "generation 0";
  description: string;
  state: "queued" | "running" | "done" | "failed" | "stopped" | "waiting";
  lines: string[];
  run_id: string | null;
  error: string | null;
  /** The size of a queued launch or of a generation 0 job; null for other jobs. */
  size?: number | null;
  queued_at?: string;
  queue_id?: string;
  reserved_usd?: number;
}

/** GitHub's branches of the repository, master first (GET /api/branches). */
export interface Branches {
  branches: string[];
}

export interface JobsView {
  jobs: Job[];
  /** Why the bucket's queue could not be read, if it could not. */
  queue_error: string | null;
}

export interface LocalForm {
  size: number;
  loop_args: string;
}

// the generations and the test matches (go3d_training/evaluation.py)

/** A line of a match log, as the generations panel gets it. */
export interface MatchSummary {
  generation: number;
  opponent: number;
  attempt: number;
  games: number;
  simulations: number;
  threshold: number;
  komi: number;
  candidate_wins: number;
  candidate_wins_as_black: number;
  candidate_wins_as_white: number;
  promoted: boolean;
  finished: string;
}

export interface Losses {
  policy: number;
  value: number;
  total: number;
}

/** What the panel shows of a generation's training.json. */
export interface TrainingSummary {
  epochs: number;
  final_loss: Losses | null;
  /** How far the held-out losses are below those of a network that knows nothing. */
  policy_gain: number | null;
  value_gain: number | null;
  records: number | null;
  samples: number | null;
  record_generations: number[] | null;
  old_komi: number | null;
  new_komi: number | null;
  duration_seconds: number | null;
}

export type Played = "engine" | "server";

export type TestOpponent = { generation: number } | { strategy: string };

/** A line of the test log, docs/model-contract.md. */
export interface TestLine {
  size: number;
  player: number;
  /** of a rejected candidate for the generation `player` */
  attempt?: number;
  opponent: TestOpponent;
  games: number;
  simulations: number;
  seed: number;
  komi: number;
  wins: number;
  wins_as_black: number;
  wins_as_white: number;
  played: Played;
  game_ids: string[];
  duration_seconds: number | null;
  finished: string;
}

export interface GenerationRow {
  generation: number;
  local: boolean;
  /** null: the bucket could not be read */
  bucket: boolean | null;
  promotion: MatchSummary | null;
  rejections: MatchSummary[];
  training: TrainingSummary | null;
  komi: number | null;
  rating: number | null;
  /** the share of its games against bots that the generation won; null: it played none */
  bot_win_rate: number | null;
  tests: TestLine[];
}

/** A size's bot series (go3d_training/series.py). */
export interface SeriesView {
  bots: string[];
  games: number;
  simulations: number;
  /** the share of its games against every bot from which on the series is not offered */
  saturation: number;
  saturated: boolean;
  /** the generation the series is offered for; null: none */
  offer: number | null;
}

/** The test jobs that a series start queued. */
export interface SeriesStarted {
  size: number;
  generation: number;
  jobs: Job[];
}

export interface BotRating {
  strategy: string;
  rating: number | null;
  games: number;
}

/** Where the model of a size's generation 0 is; in the bucket null if it could not be read. */
export interface GenerationZero {
  local: boolean;
  bucket: boolean | null;
}

export interface SizeGenerations {
  size: number;
  generations: GenerationRow[];
  bots: BotRating[];
  tests: TestLine[];
  series: SeriesView;
  generation_zero: GenerationZero;
}

export interface GenerationsView {
  sizes: SizeGenerations[];
  bucket_error: string | null;
}

export interface TestForm {
  size: number;
  generation: number;
  opponent: TestOpponent;
  games: number;
  simulations: number;
  played: Played;
  seed?: number;
}

export interface TestRequest {
  size: number;
  player: number;
  opponent: TestOpponent;
  games: number;
  simulations: number;
  seed: number;
  played: Played;
}

export interface TestGame {
  number: number;
  game_id: string;
  player_is_black: boolean;
  player_won: boolean | null;
  replay: string;
}

export interface TestJob extends Omit<Job, "kind" | "state" | "size"> {
  kind: "test";
  state: "queued" | "running" | "done" | "failed" | "stopped";
  request: TestRequest | null;
  result: TestLine | null;
  games: TestGame[];
}

export interface TestsView {
  jobs: TestJob[];
  replay_server: string;
  save_dir: string;
}

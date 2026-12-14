// The JSON of the training dashboard's API (go3d_training/dashboard.py, runs.py).

export type Outcome =
  | "booting"
  | "running"
  | "done"
  | "stopped"
  | "reclaimed"
  | "failed"
  | "deadline";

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
  started: string | null;
  ended: string | null;
  elapsed_seconds: number | null;
  end_line: string | null;
  match_result: string | null;
  cost_usd: number | null;
  region: string | null;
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
  vcpus: number;
  memory_gib: number;
  gpu: string;
  gpu_gib: number;
  description: string;
}

export interface Prices {
  offers: Offer[];
  excluded_by_errors: string[];
  surveyed_at: string | null;
  error: string | null;
  failed_at?: string;
}

export interface Month {
  month: string;
  reserved_usd: number;
  month_limit_usd: number;
  run_limit_usd: number;
}

export interface Defaults {
  commit: string | null;
  sizes: number[];
  environment: string;
  note: string;
  max_relaunches: number;
}

export interface LaunchForm {
  commit: string;
  size: number;
  hours: number;
  loop_args: string;
  relaunches: number;
}

export interface Plan {
  plan_id: string;
  expires: string;
  commit: string;
  hours: number;
  loop_args: string[];
  relaunches: number;
  offers: Offer[];
  reservation: {
    usd: number;
    hours: number;
    max_price_usd: number;
    overhead_usd_per_hour: number;
    description: string;
  };
  month: { reserved_usd: number; after_usd: number; limit_usd: number };
  run_limit_usd: number;
  lines: string[];
}

export interface Job {
  job_id: string;
  kind: "launch" | "relaunch";
  description: string;
  state: "queued" | "running" | "done" | "failed";
  lines: string[];
  run_id: string | null;
  error: string | null;
}

export interface LocalForm {
  size: number;
  loop_args: string;
}

// What the generations panel and the test matches show of the API's values, and the checks of
// the test match form (go3d_training/evaluation.py checks them again).

import { NONE, isActive } from "./format";
import type {
  GenerationRow,
  Job,
  MatchSummary,
  SeriesView,
  SizeGenerations,
  TestForm,
  TestJob,
  TestLine,
  TestOpponent,
  TrainingSummary,
} from "./types";

/** The server's limits of a test match, until its defaults have come. */
export const MAX_GAMES = 1000;
export const SERVER_MAX_GAMES = 10;
export const MAX_SIMULATIONS = 10_000;
export const SIMULATIONS = 200;

/** A promotion match, e.g. "60 of 100, attempt 2". */
export function promotion(match: MatchSummary | null): string {
  if (!match) return NONE;
  return `${match.candidate_wins} of ${match.games}, attempt ${match.attempt}`;
}

/** The rejected attempts of a generation, e.g. "attempt 1: 50 of 100". */
export function rejections(matches: MatchSummary[]): string {
  if (!matches.length) return NONE;
  return matches.map((m) => `attempt ${m.attempt}: ${m.candidate_wins} of ${m.games}`).join("; ");
}

/** The losses of the last epoch of training, e.g. "policy 3.90, value 0.70". */
export function finalLoss(training: TrainingSummary | null): string {
  const loss = training?.final_loss;
  if (!loss) return NONE;
  return `policy ${loss.policy.toFixed(2)}, value ${loss.value.toFixed(2)}`;
}

function signed(value: number): string {
  return `${value < 0 ? "" : "+"}${value.toFixed(2)}`;
}

/** What the network learned over knowing nothing, e.g. "policy +0.50, value +0.25". */
export function gains(training: TrainingSummary | null): string {
  const policy = training?.policy_gain ?? null;
  const value = training?.value_gain ?? null;
  if (policy === null || value === null) return NONE;
  return `policy ${signed(policy)}, value ${signed(value)}`;
}

export function count(value: number | null | undefined): string {
  return value === null || value === undefined ? NONE : String(value);
}

export function komi(value: number | null | undefined): string {
  return value === null || value === undefined ? NONE : value.toFixed(1);
}

/** A rating on the Elo scale, whole, with its sign: generation 0 is 0. */
export function rating(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return NONE;
  const rounded = Math.round(value);
  return rounded > 0 ? `+${rounded}` : String(rounded);
}

/** The kind of the job that exports and publishes a size's generation 0. */
export const GENERATION_ZERO_JOB = "generation 0";

function creatingZero(job: Job, size?: number): boolean {
  return job.kind === GENERATION_ZERO_JOB && (size === undefined || job.size === size);
}

/** Whether the panel offers "create generation 0" for a size: only for one whose bucket has no
 * generation 0, which the bucket must have answered, and none of whose such jobs is under way. */
export function offersGenerationZero(size: SizeGenerations, jobs: Job[]): boolean {
  if (size.generation_zero.bucket !== false) return false;
  return !jobs.some((job) => creatingZero(job, size.size) && isActive(job));
}

/** What "create generation 0" does for a size that the panel offers it for. */
export function generationZeroText(size: SizeGenerations): string {
  const publish = "publishes it to the bucket, after which the size launches like any other";
  if (size.generation_zero.local) {
    return `Generation 0 of size ${size.size} is in the local store only: "create generation 0" ${publish}.`;
  }
  return (
    `No generation 0 of size ${size.size} in the bucket: "create generation 0" exports it ` +
    `untrained (6 blocks of 64 channels, komi 4.5, seed 0) and ${publish}.`
  );
}

/** Whether a generation 0 job that `before` had under way has ended in `after`, so that the
 * panel lists what it published. */
export function generationZeroEnded(before: Job[], after: Job[]): boolean {
  const running = new Set(
    before.filter((job) => creatingZero(job) && isActive(job)).map((job) => job.job_id),
  );
  return after.some((job) => running.has(job.job_id) && !isActive(job));
}

/** Where a generation is stored. */
export function where(row: GenerationRow): string {
  if (row.bucket === null) return row.local ? "local (bucket not read)" : NONE;
  if (row.local && row.bucket) return "local, bucket";
  return row.local ? "local only" : "bucket only";
}

export function opponent(value: TestOpponent): string {
  return "generation" in value ? `generation ${value.generation}` : `bot ${value.strategy}`;
}

/** A test match's player: the generation, or "10-8" for the 8th rejected candidate for 10. */
export function testPlayer(line: TestLine): string {
  return line.attempt === undefined ? `${line.player}` : `${line.player}-${line.attempt}`;
}

/** A test match's result for its player, e.g. "7 of 10 against bot closestToCenter (engine)". */
export function testResult(line: TestLine): string {
  return `${line.wins} of ${line.games} against ${opponent(line.opponent)} (${line.played})`;
}

/** The strategies of a comma-separated list, without blanks. */
export function strategies(text: string): string[] {
  return text
    .split(",")
    .map((name) => name.trim())
    .filter((name) => name.length > 0);
}

export interface FormLimits {
  local: number[];
  strategies: string[];
  maxGames: number;
  serverMaxGames: number;
  maxSimulations: number;
}

/** A test match form, refused with the reason if it is not valid. */
export function testProblem(form: TestForm, limits: FormLimits): string | null {
  if (!limits.local.includes(form.generation)) {
    return `generation ${form.generation} is not in the local store`;
  }
  const opponent = opponentProblem(form, limits);
  if (opponent) return opponent;
  if (form.seed !== undefined && (!Number.isSafeInteger(form.seed) || form.seed < 0)) {
    return "the seed must be a whole number from 0, or empty for one from the clock";
  }
  const most = form.played === "server" ? limits.serverMaxGames : limits.maxGames;
  if (!Number.isInteger(form.games) || form.games < 2 || form.games > most || form.games % 2) {
    return `the games must be an even number from 2 to ${most}`;
  }
  if (
    !Number.isInteger(form.simulations) ||
    form.simulations < 1 ||
    form.simulations > limits.maxSimulations
  ) {
    return `the simulations must be a whole number from 1 to ${limits.maxSimulations}`;
  }
  return null;
}

/** Why the form's opponent cannot play: a generation it cannot meet, or a bot's strategies. */
function opponentProblem(form: TestForm, limits: FormLimits): string | null {
  if ("generation" in form.opponent) {
    if (form.opponent.generation === form.generation) return "a generation cannot play itself";
    if (!limits.local.includes(form.opponent.generation)) {
      return `generation ${form.opponent.generation} is not in the local store`;
    }
    return null;
  }
  const names = strategies(form.opponent.strategy);
  if (!names.length) return "name the strategies of the bot";
  const unknown = names.filter((name) => !limits.strategies.includes(name));
  return unknown.length ? `no strategy ${unknown.join(", ")}` : null;
}

/** A test match's result so far: the logged line, or the games a server played. */
export function jobResult(job: TestJob): string {
  if (job.result) return testResult(job.result);
  const played = job.games.filter((game) => game.player_won !== null);
  if (!played.length) return NONE;
  const won = played.filter((game) => game.player_won).length;
  return `${won} of ${played.length} played`;
}

/** The generations a size's table shows at first; the older ones are folded away. */
export const RECENT_GENERATIONS = 5;

/** A size's generations (oldest first) as the older ones and the latest few. */
export function recentGenerations(rows: readonly GenerationRow[]): {
  older: GenerationRow[];
  recent: GenerationRow[];
} {
  const cut = Math.max(0, rows.length - RECENT_GENERATIONS);
  return { older: rows.slice(0, cut), recent: rows.slice(cut) };
}

/** What the panel says of a size's bot series: what starting it plays, or why it is not
 * offered any more; null when there is nothing to say. Nothing plays until the user starts it,
 * since the games load this machine. */
export function seriesText(series: SeriesView): string | null {
  if (series.offer !== null) {
    const bots = series.bots.join(", ");
    const settings = `${series.games} games each at ${series.simulations} simulations`;
    return `Generation ${series.offer} has not played the bot series (${bots}; ${settings}): it plays here only when you start it.`;
  }
  if (series.saturated) {
    const share = Math.round(series.saturation * 100);
    return `The newest generation that played the bot series won ${share}% or more of its games against every bot: the series is not offered any more. Test matches can still be started by hand.`;
  }
  return null;
}

/** Whether the panel offers a size's bot series: not while a test match of one of its bots is
 * queued or running for the offered generation, which the start has queued already. */
export function offersSeries(series: SeriesView, tests: TestJob[], size: number): boolean {
  if (series.offer === null) return false;
  return !tests.some(
    (job) =>
      isActive(job) &&
      job.request?.size === size &&
      job.request.player === series.offer &&
      "strategy" in job.request.opponent &&
      series.bots.includes(job.request.opponent.strategy),
  );
}

/** Why a size has no generation to play a test match with, and how one gets into the local
 * store: the page only plays generations of the store (`models/<size>/`), which a local run of
 * the size fills from the bucket's published ones, and "create generation 0" fills with an
 * untrained generation 0. */
export function noLocalGenerationText(size: number, entry: SizeGenerations | undefined): string {
  const inBucket = entry?.generations.filter((row) => row.bucket && !row.local).length ?? 0;
  const base = `no generation of size ${size} in the local store, and test matches play only those.`;
  if (inBucket) {
    const these = inBucket === 1 ? "The bucket has 1 generation" : `The bucket has ${inBucket}`;
    return `${base} ${these}: starting a local run of size ${size} (Local panel) copies them.`;
  }
  return `${base} "create generation 0" in the Generations panel makes an untrained one.`;
}

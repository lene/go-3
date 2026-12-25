// What the page shows of the API's values.

import type {
  Job,
  LaunchForm,
  Month,
  Outcome,
  Plan,
  Prices,
  Progress,
  Relaunch,
  Run,
  TestJob,
} from "./types";

export const NONE = "—";

/** The branch whose head a launch without a commit or branch runs (launches.DEFAULT_BRANCH). */
export const DEFAULT_BRANCH = "master";

/** The page polls the API this often; the API reads the bucket at most every 30 s. */
export const POLL_SECONDS = 30;
export const POLL_MS = POLL_SECONDS * 1000;

/** The class of an outcome's cell, "outcome-exceeded-rejections" for "exceeded rejections". */
export function outcomeClass(outcome: Outcome): string {
  return `outcome-${outcome.replaceAll(" ", "-")}`;
}

/** A count and its noun, "1 run" or "4 runs". */
export function plural(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

/** A duration as hours and minutes, e.g. "6 h 12 m". */
export function duration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return NONE;
  const minutes = Math.floor(seconds / 60);
  return `${Math.floor(minutes / 60)} h ${String(minutes % 60).padStart(2, "0")} m`;
}

export function usd(value: number | null | undefined): string {
  return value === null || value === undefined ? NONE : `${value.toFixed(2)} USD`;
}

/** The month's budget as lines that add up: what ended runs cost, what runs not yet ended hold
 * back (their reservation, the most they may cost), the two together against the limit, and
 * what is left. */
export function monthLines(month: Month): string[] {
  const held = Math.max(0, month.counted_usd - month.settled_usd);
  return [
    `spent by ended runs: ${usd(month.settled_usd)}`,
    `held for runs not ended yet: ${usd(held)}`,
    `used: ${usd(month.counted_usd)} of the limit of ${usd(month.month_limit_usd)}`,
    `left: ${usd(month.remaining_usd)}`,
  ];
}

export function price(value: number): string {
  return `${value.toFixed(4)} USD/h`;
}

/** AWS's spot placement score of an offer's zone, out of 10. */
export function score(value: number | null): string {
  return value === null ? NONE : `${value} of 10`;
}

export function progress(value: Progress | null): string {
  if (value === null) return NONE;
  return value.unit === "games"
    ? `${value.done} of ${value.total}`
    : `${value.done} of ${value.total} ${value.unit}`;
}

/** A time of the API (UTC, ISO 8601) as "2026-12-10 08:00 UTC". */
export function time(value: string | null | undefined): string {
  if (!value) return NONE;
  const match = /^(\d{4}-\d\d-\d\d)T(\d\d:\d\d)/.exec(value);
  return match ? `${match[1]} ${match[2]} UTC` : value;
}

/** A run's short label, "12-10 08:00 · 9 · be4b25e": its start (UTC), size and commit, or
 * "local" for a run of this machine; the run id if it has no start. */
export function runLabel(run: Run): string {
  const match = /^\d{4}-(\d\d-\d\d)T(\d\d:\d\d)/.exec(run.started ?? "");
  if (!match) return run.run_id;
  const source = run.kind === "local" ? "local" : (run.commit ?? "?").slice(0, 7);
  return `${match[1]} ${match[2]} · ${run.size ?? "?"} · ${source}`;
}

/** What the watcher does about a run's relaunch, if anything. */
export function relaunchStatus(relaunch: Relaunch | undefined): string | null {
  if (!relaunch) return null;
  if (relaunch.relaunched_as) return `relaunched as ${relaunch.relaunched_as}`;
  if (relaunch.pending) return "relaunching";
  const error = relaunch.last_error ? `: ${relaunch.last_error}` : "";
  // given up without a try: the chain has used up its hours or promotions
  if (relaunch.gave_up && relaunch.tries === 0) return `not relaunched${error}`;
  if (relaunch.gave_up) return `gave up after ${relaunch.tries} tries${error}`;
  if (relaunch.next_try) {
    const tries = `try ${relaunch.tries} of ${relaunch.max_tries} failed`;
    return `retrying at ${time(relaunch.next_try)}, ${tries}${error}`;
  }
  return null;
}

/** The stage column: the step, or why there is none. */
export function stage(run: Run): string {
  if (run.stage) return run.stage;
  if (run.outcome === "waiting") return "waiting for a host";
  if (run.outcome === "booting") return "booting";
  return run.running ? "setting up" : NONE;
}

/** The host of a cloud run and, in a group, which of the hosts it can have. */
export function hostLine(run: Run): string {
  const place = run.zone ?? run.region;
  // the log counts the hosts: one that boots or is waited for is not in it yet
  const coming = run.outcome === "waiting" || run.outcome === "booting";
  const which = `host ${run.hosts + (coming ? 1 : 0)} of ${(run.relaunch?.allowed ?? 0) + 1}`;
  if (run.outcome === "waiting") return `waiting for ${which} in ${place}`;
  const instance = run.instance_id ? `, ${run.instance_id}` : "";
  const state = run.host_state ? ` (${run.host_state})` : "";
  const host = `${run.instance_type ?? "any type"} in ${place}${instance}${state}`;
  return run.group ? `${which}: ${host}` : host;
}

/** When the run's current step is expected to end, at the pace it has had since it began; null
 * for an ended run, a step without a start time or progress, and one that has made none yet. */
export function stageEta(run: Run, now: Date): Date | null {
  const { progress: done, stage_started: began } = run;
  if (!run.running || !done || !began || done.done <= 0 || done.done >= done.total) return null;
  const elapsed = now.getTime() - new Date(began).getTime();
  if (!Number.isFinite(elapsed) || elapsed <= 0) return null;
  return new Date(now.getTime() + (elapsed * (done.total - done.done)) / done.done);
}

/** What a run's row says when the mouse is over it: when the run started and, if it still
 * runs, since when its step goes and about when that ends. */
export function runTooltip(run: Run, now: Date): string {
  const lines = [`started ${time(run.started)}`];
  if (run.ended) lines.push(`ended ${time(run.ended)}`);
  if (run.running && run.stage_started) {
    lines.push(`${stage(run)}: since ${time(run.stage_started)}`);
  }
  const eta = stageEta(run, now);
  if (eta) lines.push(`${stage(run)}: ends about ${time(eta.toISOString())} (an estimate)`);
  return lines.join("\n");
}

export function canStop(run: Run): boolean {
  return run.running && !(run.stop_requested_at && run.kind === "local");
}

/** Whether a job, a launch or a test match, is queued or running: it can still be stopped. */
export function isActive(job: Pick<Job, "state"> | Pick<TestJob, "state">): boolean {
  return job.state === "queued" || job.state === "running";
}

/** Whether a job is a launch in the bucket's queue, which any dashboard can cancel. */
export function canCancel(job: Job): boolean {
  return job.state === "waiting" && Boolean(job.queue_id);
}

/** The most a queued plan may reserve at its start. */
function queuedLimit(plan: Plan): string {
  return usd(plan.highest_reservation_usd ?? plan.reservation.usd);
}

/** What confirming a plan does: launch it now, or queue it behind what its size waits for. */
export function confirmText(plan: Plan): string {
  return plan.queued_behind === null
    ? `confirm: reserve ${usd(plan.reservation.usd)} and launch`
    : `confirm: queue, to reserve at most ${queuedLimit(plan)} at its start`;
}

/** The commit a plan runs: a queued one without a commit given runs its branch's head at its
 * start. */
export function planCommit(plan: Plan): string {
  return plan.queued_behind !== null && !plan.commit_given
    ? `${plan.branch} at its start`
    : `commit ${plan.commit}`;
}

/** Where a plan's commit comes from: the hash given, or the head of its branch on GitHub now. */
export function planSource(plan: Plan): string {
  return plan.commit_given
    ? `commit ${plan.commit}, as given`
    : `commit ${plan.commit}, the head of ${plan.branch} on GitHub now`;
}

/** What a plan's spot bid does; null without one. */
export function bidText(plan: Plan): string | null {
  if (plan.max_price_usd === null) return null;
  const bid = price(plan.max_price_usd);
  return `Spot bid ${bid}: only the offers at or below it, each reserved at the bid. A relaunch after a spot reclaim keeps it.`;
}

/** A GPU of the launch form with its cheapest price and best placement score of the last spot
 * survey, or the GPU alone if the survey has no offer of it. */
export function gpuLabel(gpu: string, prices: Prices | null): string {
  const offer = prices?.gpus?.[gpu];
  return offer ? `${gpu}, from ${price(offer.price_usd)}, score ${score(offer.score)}` : gpu;
}

/** What a plan's choice of GPU does; null without one. */
export function hostText(plan: Plan): string | null {
  if (!plan.host_choice) return null;
  return `Only ${plan.host_choice} hosts, here and in the relaunches after a spot reclaim.`;
}

/** When a queued plan starts: with a bid at the offers' price then, without one only on offers
 * that reserve at most the highest reservation confirmed. */
export function queuedStartText(plan: Plan): string {
  return plan.max_price_usd === null
    ? `only on offers that reserve at most ${queuedLimit(plan)} and still fit the limits`
    : `on the offers at or below the bid of ${price(plan.max_price_usd)}, if it still fits the limits`;
}

/** A time as the viewer's local "Sun 12-20 14:05"; `timeZone` stands in for the viewer's. */
export function localMinute(at: Date, timeZone?: string): string {
  const parts: Record<string, string> = Object.fromEntries(
    new Intl.DateTimeFormat("en-GB", {
      timeZone,
      weekday: "short",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    })
      .formatToParts(at)
      .map((part) => [part.type, part.value]),
  );
  return `${parts.weekday} ${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`;
}

/** When a plan's run reaches its deadline, its hours after its launch: the local time if it is
 * confirmed `now`, or the hours after it starts if it is queued. */
export function deadlineText(plan: Plan, now: Date, timeZone?: string): string {
  if (plan.queued_behind) return `${plan.hours} h after it starts`;
  const at = new Date(now.getTime() + plan.hours * 3_600_000);
  return `about ${localMinute(at, timeZone)} if confirmed now`;
}

/** The spot bid of a launch form as a number, a decimal comma read as a point; null if empty. */
function bidValue(bid: string): number | null {
  return bid.trim() === "" ? null : Number(bid.trim().replace(",", "."));
}

/** The spot bid of a launch form, refused with the reason if it is given but no number above 0. */
export function bidProblem(bid: string): string | null {
  const value = bidValue(bid);
  if (value === null) return null;
  return Number.isFinite(value) && value > 0 ? null : "the spot bid must be a number above 0";
}

/** The launch form to plan: the spot bid as `max_price_usd`, left out when it is empty. */
export function launchForm(fields: Omit<LaunchForm, "max_price_usd">, bid: string): LaunchForm {
  const value = bidValue(bid);
  return value === null ? { ...fields } : { ...fields, max_price_usd: value };
}

/** The server's most relaunches, until its defaults have come. */
export const MAX_RELAUNCHES = 20;

/** A count of relaunches, refused with the reason if it is not a whole number from 0 to `most`. */
export function relaunchCountProblem(count: number, most: number): string | null {
  if (!Number.isInteger(count) || count < 0 || count > most) {
    return `the relaunches must be a whole number from 0 to ${most}`;
  }
  return null;
}

/** The hours and the relaunches of a launch form, refused with the reason if they are not valid;
 * the size is one of the defaults' sizes, which the server checks again. */
export function launchProblem(hours: number, relaunches: number, most = MAX_RELAUNCHES): string | null {
  if (!(hours > 0) || !Number.isFinite(hours)) return "the hours must be more than 0";
  return relaunchCountProblem(relaunches, most);
}

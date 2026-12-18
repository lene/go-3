// The log of a run as the detail panel shows it: each line parsed into its time, the GPU load
// in front of a loop line and its text, filtered by kind and by a search text.

/** A host line (cloud_bootstrap.sh), a line of the loop or of its steps, or raw output. */
export type LineKind = "host" | "loop" | "raw";

export interface LogEntry {
  /** The line's place in the log's tail, its key in the view. */
  index: number;
  kind: LineKind;
  /** The line's time, UTC as in the log; an untimed line has another line's (see `parseLog`). */
  time: string | null;
  /** Whether the time is another line's: the line itself has none. */
  carried: boolean;
  /** The GPU load in front of a loop line without its "gpu", e.g. "87% 5120/24576 MiB". */
  gpu: string | null;
  text: string;
}

/** The kinds that the log view shows. */
export type LogFilter = Record<LineKind, boolean>;

export const LINE_KINDS: readonly LineKind[] = ["loop", "host", "raw"];

/** Loop and host lines; the raw output of the steps hidden. */
export const DEFAULT_FILTER: LogFilter = { loop: true, host: true, raw: false };

/** The log box is this many entries high. */
export const LOG_ROWS = 20;

// the patterns of runs.HOST_LINE, runs.TIMED_LINE and gpu.FIELD
const LINE_TIME = String.raw`\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ`;
const GPU_FIELD = String.raw`gpu (\d+% \d+/\d+ MiB)`;
const HOST_LINE = new RegExp(`^(${LINE_TIME}) go3d-training: (.*)$`);
const TIMED_LINE = new RegExp(`^(${LINE_TIME}) (?:${GPU_FIELD} )?(.*)$`);

interface Parsed {
  kind: LineKind;
  time: string | null;
  gpu: string | null;
  text: string;
}

function parseLine(line: string): Parsed {
  const host = HOST_LINE.exec(line);
  if (host) return { kind: "host", time: host[1], gpu: null, text: host[2] };
  const timed = TIMED_LINE.exec(line);
  if (timed) return { kind: "loop", time: timed[1], gpu: timed[2] ?? null, text: timed[3] };
  return { kind: "raw", time: null, gpu: null, text: line };
}

/** The entries of a log's lines. An untimed line takes the time of the line before it, and the
 * untimed lines at the start that of the first timed line. */
export function parseLog(lines: readonly string[]): LogEntry[] {
  const parsed = lines.map(parseLine);
  const first = parsed.find((line) => line.time !== null)?.time ?? null;
  return parsed.reduce<{ entries: LogEntry[]; last: string | null }>(
    ({ entries, last }, line, index) => {
      const time = line.time ?? last;
      const entry = { ...line, index, time, carried: line.time === null && time !== null };
      return { entries: [...entries, entry], last: time };
    },
    { entries: [], last: first },
  ).entries;
}

/** The entries of the kinds the filter shows whose text or GPU load has the search text, in
 * any case. */
export function filterLog(
  entries: readonly LogEntry[],
  filter: LogFilter,
  search: string,
): LogEntry[] {
  const needle = search.trim().toLowerCase();
  return entries.filter(
    (entry) =>
      filter[entry.kind] &&
      (needle === "" || `${entry.gpu ?? ""} ${entry.text}`.toLowerCase().includes(needle)),
  );
}

/** Whether the filter shows every kind. */
export function showsAll(filter: LogFilter): boolean {
  return LINE_KINDS.every((kind) => filter[kind]);
}

/** The filter that shows every kind. */
export const ALL_KINDS: LogFilter = { loop: true, host: true, raw: true };

/** The filter after a click on "all": every kind, or the default again if it showed every kind. */
export function toggleAll(filter: LogFilter): LogFilter {
  return showsAll(filter) ? { ...DEFAULT_FILTER } : { ...ALL_KINDS };
}

/** How many entries of each kind a log has. */
export function kindCounts(entries: readonly LogEntry[]): Record<LineKind, number> {
  return entries.reduce(
    (counts, entry) => ({ ...counts, [entry.kind]: counts[entry.kind] + 1 }),
    { loop: 0, host: 0, raw: 0 },
  );
}

/** A log time as the viewer's local "MM-DD HH:MM:SS"; `timeZone` stands in for the viewer's. */
export function localTime(value: string | null, timeZone?: string): string {
  if (value === null) return "";
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return value;
  const parts: Record<string, string> = Object.fromEntries(
    new Intl.DateTimeFormat("en-GB", {
      timeZone,
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    })
      .formatToParts(at)
      .map((part) => [part.type, part.value]),
  );
  return `${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
}

/** A box scrolled to within this many pixels of its end counts as at its end. */
export const END_SLACK_PX = 8;

/** Whether a scrolled box shows its end, so that new entries keep it there. */
export function atEnd(scrollTop: number, clientHeight: number, scrollHeight: number): boolean {
  return scrollHeight - scrollTop - clientHeight <= END_SLACK_PX;
}

/** The scroll position of the log box and its size. */
export interface LogScroll {
  scrollTop: number;
  clientHeight: number;
  scrollHeight: number;
}

/** What changes whether the log box follows its latest entry: another run is selected (or its
 * log is loaded anew), or the operator scrolls. A poll or a filter changes nothing. */
export type FollowEvent = { kind: "selected" } | ({ kind: "scrolled" } & LogScroll);

/** Whether the log box follows its latest entry after `event`: a new run's log starts at its
 * latest entry, and a scroll follows only if it ends at the box's end. */
export function follows(event: FollowEvent): boolean {
  return event.kind === "selected"
    ? true
    : atEnd(event.scrollTop, event.clientHeight, event.scrollHeight);
}

/** Where the log box scrolls after it renders: to its end if it follows the latest entry, else
 * where the operator left it. */
export function scrollAfterRender(following: boolean, box: LogScroll): number {
  return following ? box.scrollHeight : box.scrollTop;
}

/** The log box's height for about `rows` entries: the header and the last `rows` rows, of the
 * heights of the rows shown, which wrap; null without rows, which leaves the box unbounded. */
export function logBoxHeight(
  rowHeights: readonly number[],
  headerHeight: number,
  rows: number = LOG_ROWS,
): number | null {
  if (rowHeights.length === 0) return null;
  const last = rowHeights.slice(-rows).reduce((sum, height) => sum + height, 0);
  return Math.ceil(headerHeight + last);
}

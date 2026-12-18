import { describe, expect, it } from "vitest";
import {
  ALL_KINDS,
  DEFAULT_FILTER,
  atEnd,
  filterLog,
  follows,
  kindCounts,
  logBoxHeight,
  localTime,
  parseLog,
  scrollAfterRender,
  showsAll,
  toggleAll,
} from "./logview";

const NO_KIND = { loop: false, host: false, raw: false };

const LOG = [
  "Reading package lists...",
  "2026-12-09T12:00:00Z go3d-training: cloning be4b25e",
  "Cloning into 'go-3'...",
  "2026-12-09T12:05:00Z gpu 87% 5120/24576 MiB promotion-loop: self-play of generation 1",
  "2026-12-09T12:06:00Z step 4711",
  "[info] compiling 12 Scala sources",
];

describe("logview", () => {
  it("parses each line into its kind, time, GPU load and text", () => {
    const [, host, , loop, step] = parseLog(LOG);
    expect(host).toEqual({
      index: 1,
      kind: "host",
      time: "2026-12-09T12:00:00Z",
      carried: false,
      gpu: null,
      text: "cloning be4b25e",
    });
    expect(loop).toMatchObject({
      kind: "loop",
      gpu: "87% 5120/24576 MiB",
      text: "promotion-loop: self-play of generation 1",
    });
    expect(step).toMatchObject({ kind: "loop", gpu: null, text: "step 4711", carried: false });
  });

  it("gives an untimed line the time of the line before it", () => {
    const entries = parseLog(LOG);
    expect(entries.map((entry) => [entry.kind, entry.time, entry.carried])).toEqual([
      ["raw", "2026-12-09T12:00:00Z", true],
      ["host", "2026-12-09T12:00:00Z", false],
      ["raw", "2026-12-09T12:00:00Z", true],
      ["loop", "2026-12-09T12:05:00Z", false],
      ["loop", "2026-12-09T12:06:00Z", false],
      ["raw", "2026-12-09T12:06:00Z", true],
    ]);
    expect(entries[0].text).toBe("Reading package lists...");
  });

  it("leaves a log without any time untimed", () => {
    expect(parseLog(["a", "b"]).map((entry) => [entry.time, entry.carried])).toEqual([
      [null, false],
      [null, false],
    ]);
    expect(parseLog([])).toEqual([]);
  });

  it("shows loop and host lines by default, raw output hidden", () => {
    const shown = filterLog(parseLog(LOG), DEFAULT_FILTER, "");
    expect(shown.map((entry) => entry.index)).toEqual([1, 3, 4]);
  });

  it("filters by kind", () => {
    const entries = parseLog(LOG);
    const only = (kind: "loop" | "host" | "raw") =>
      filterLog(entries, { ...NO_KIND, [kind]: true }, "").map((entry) => entry.index);
    expect(only("host")).toEqual([1]);
    expect(only("loop")).toEqual([3, 4]);
    expect(only("raw")).toEqual([0, 2, 5]);
    expect(filterLog(entries, ALL_KINDS, "")).toHaveLength(LOG.length);
  });

  it("narrows down to the lines with the search text, in any case", () => {
    const entries = parseLog(LOG);
    const found = (search: string) =>
      filterLog(entries, ALL_KINDS, search).map((entry) => entry.index);
    expect(found("CLONING")).toEqual([1, 2]);
    expect(found("  87%  ")).toEqual([3]);
    expect(found("nothing like it")).toEqual([]);
    expect(filterLog(entries, DEFAULT_FILTER, "scala")).toEqual([]);
  });

  it("tells whether a filter shows every kind, and toggles all of them", () => {
    expect(showsAll(ALL_KINDS)).toBe(true);
    expect(showsAll(DEFAULT_FILTER)).toBe(false);
    expect(toggleAll(DEFAULT_FILTER)).toEqual(ALL_KINDS);
    expect(toggleAll({ ...NO_KIND, raw: true })).toEqual(ALL_KINDS);
    expect(toggleAll(ALL_KINDS)).toEqual(DEFAULT_FILTER);
  });

  it("counts the lines of each kind", () => {
    expect(kindCounts(parseLog(LOG))).toEqual({ loop: 2, host: 1, raw: 3 });
  });

  it("shows a time in the viewer's time zone", () => {
    expect(localTime("2026-12-09T12:05:07Z", "UTC")).toBe("12-09 12:05:07");
    expect(localTime("2026-12-09T23:45:00Z", "Asia/Kolkata")).toBe("12-10 05:15:00");
    expect(localTime("2026-12-09T12:05:07Z")).toMatch(/^\d\d-\d\d \d\d:\d\d:\d\d$/);
    expect(localTime(null)).toBe("");
    expect(localTime("not a time")).toBe("not a time");
  });

  it("tells whether a scrolled box shows its end", () => {
    expect(atEnd(600, 400, 1000)).toBe(true);
    expect(atEnd(594, 400, 1000)).toBe(true);
    expect(atEnd(500, 400, 1000)).toBe(false);
    expect(atEnd(0, 400, 300)).toBe(true);
  });

  it("starts a new log at its latest entry", () => {
    const following = follows({ kind: "selected" });
    expect(following).toBe(true);
    expect(scrollAfterRender(following, { scrollTop: 0, clientHeight: 400, scrollHeight: 2000 })).toBe(
      2000,
    );
  });

  it("keeps a box the operator scrolled up where it is after a poll", () => {
    const following = follows({ kind: "scrolled", scrollTop: 100, clientHeight: 400, scrollHeight: 2000 });
    expect(following).toBe(false);
    // the poll brought more lines: the box stays at the operator's place
    expect(scrollAfterRender(following, { scrollTop: 100, clientHeight: 400, scrollHeight: 2400 })).toBe(
      100,
    );
    // scrolled back to the end, it follows the latest entry again
    const back = follows({ kind: "scrolled", scrollTop: 1600, clientHeight: 400, scrollHeight: 2000 });
    expect(scrollAfterRender(back, { scrollTop: 1600, clientHeight: 400, scrollHeight: 2400 })).toBe(2400);
  });

  it("sizes the log box to the last 20 entries, however they wrap", () => {
    const heights = [...Array(30).fill(17), ...Array(10).fill(34)];
    // the last 20: 10 of one line and 10 wrapped to two
    expect(logBoxHeight(heights, 20)).toBe(20 + 10 * 17 + 10 * 34);
    expect(logBoxHeight([17, 34.4], 20)).toBe(72);
    expect(logBoxHeight([17, 17, 17], 20, 2)).toBe(54);
    expect(logBoxHeight([], 20)).toBeNull();
  });
});

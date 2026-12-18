import { describe, expect, it } from "vitest";
import { Api } from "./api";
import { saveMonthLimit } from "./month";
import type { Month } from "./types";

const MONTH: Month = {
  month: "2026-12",
  reserved_usd: 6.2,
  settled_usd: 0,
  counted_usd: 6.2,
  remaining_usd: 43.8,
  month_limit_usd: 50,
  run_limit_usd: 10,
};

function api(status: number, body: unknown, posted: unknown[] = []) {
  return new Api(async (_input, init) => {
    posted.push(JSON.parse(String(init?.body)));
    return new Response(JSON.stringify(body), { status });
  });
}

describe("saveMonthLimit", () => {
  it("answers the month with the limit saved", async () => {
    const posted: unknown[] = [];
    expect(await saveMonthLimit(api(200, MONTH, posted), 50)).toEqual({ month: MONTH, error: null });
    expect(posted).toEqual([{ month_limit_usd: 50 }]);
  });

  it("shows the reason the server refuses a value", async () => {
    const reason = "the monthly limit of 9.00 USD must be at least the per-run limit of 10.00 USD";
    expect(await saveMonthLimit(api(400, { error: reason }), 9)).toEqual({
      month: null,
      error: reason,
    });
  });

  it("sends nothing for an empty input", async () => {
    const posted: unknown[] = [];
    for (const value of [null, Number.NaN]) {
      expect(await saveMonthLimit(api(200, MONTH, posted), value)).toEqual({
        month: null,
        error: "the monthly limit must be a number",
      });
    }
    expect(posted).toEqual([]);
  });
});

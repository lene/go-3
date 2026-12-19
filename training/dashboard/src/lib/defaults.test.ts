import { describe, expect, it } from "vitest";
import { ApiError } from "./api";
import { NO_DEFAULTS, loadDefaults, missingSizesText } from "./defaults";
import type { Defaults } from "./types";

const DEFAULTS: Defaults = {
  sizes: [5, 7, 9, 11, 13],
  environment: "prod",
  note: "n",
  max_relaunches: 20,
  strategies: ["closestToCenter"],
  max_games: 1000,
  server_max_games: 10,
  max_simulations: 10_000,
  simulations: 200,
  loop_options: [],
};

describe("defaults", () => {
  it("keeps the error of a failed load and loads again on the next refresh", async () => {
    let calls = 0;
    const failing = async (): Promise<Defaults> => {
      calls += 1;
      throw new ApiError(502, "the dashboard does not answer");
    };
    const failed = await loadDefaults(NO_DEFAULTS, failing);
    expect(failed).toEqual({ defaults: null, error: "the dashboard does not answer" });
    const loaded = await loadDefaults(failed, async () => DEFAULTS);
    expect(loaded).toEqual({ defaults: DEFAULTS, error: null });
    expect(calls).toBe(1);
  });

  it("asks no more once it has the defaults", async () => {
    const loaded = { defaults: DEFAULTS, error: null };
    const never = async (): Promise<Defaults> => {
      throw new Error("asked again");
    };
    expect(await loadDefaults(loaded, never)).toBe(loaded);
  });

  it("says why a form has no sizes", () => {
    expect(missingSizesText(null)).toBe("loading the sizes…");
    expect(missingSizesText("502 Bad Gateway")).toBe(
      "no sizes, the defaults did not load: 502 Bad Gateway",
    );
  });
});

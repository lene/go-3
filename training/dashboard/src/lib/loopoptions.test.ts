import { describe, expect, it } from "vitest";
import { loopOptions } from "./fixtures";
import { FIRST_VALUE, loopArgs, startValues } from "./loopoptions";

const OPTIONS = loopOptions();
const START = startValues(OPTIONS, {});

describe("loop options", () => {
  it("starts the fields at their defaults and the promotions at one", () => {
    expect(START).toEqual({
      promotions: FIRST_VALUE,
      max_rejections: 3,
      selfplay_games: 200,
      match_games: 100,
      threshold: 55,
      simulations: 200,
      parallel: 32,
    });
    expect(startValues(OPTIONS, { simulations: 400 }).simulations).toBe(400);
  });

  it("sends only the promotions with the defaults", () => {
    expect(loopArgs(OPTIONS, { ...START, promotions: 5 }, "")).toEqual({
      args: "--promotions 5",
      problem: null,
    });
  });

  it("sends a changed field after the promotions", () => {
    const values = { ...START, promotions: 5, simulations: 400 };
    expect(loopArgs(OPTIONS, values, "").args).toBe("--promotions 5 --simulations 400");
  });

  it("appends the advanced text after the fields", () => {
    const values = { ...START, promotions: 5, threshold: 60 };
    expect(loopArgs(OPTIONS, values, "  --device cpu ").args).toBe(
      "--promotions 5 --threshold 60 --device cpu",
    );
  });

  it("keeps the default of an emptied field", () => {
    const values = { ...START, simulations: undefined, parallel: null, threshold: Number.NaN };
    expect(loopArgs(OPTIONS, values, "").args).toBe("--promotions 1");
  });

  it("refuses an option that is a field and in the advanced text, naming it", () => {
    const values = { ...START, threshold: 60 };
    const refused = {
      args: null,
      problem: "--threshold is a field and in the advanced text",
    };
    expect(loopArgs(OPTIONS, values, "--threshold 70")).toEqual(refused);
    expect(loopArgs(OPTIONS, values, "--device cpu --threshold=70")).toEqual(refused);
    // an abbreviation, as the loop's parser reads it
    expect(loopArgs(OPTIONS, values, "--thr 70")).toEqual(refused);
    expect(loopArgs(OPTIONS, values, "--promotions 2").problem).toBe(
      "--promotions is a field and in the advanced text",
    );
  });

  it("leaves an abbreviation of several fields, and other options, to the server", () => {
    expect(loopArgs(OPTIONS, START, "--p 2").args).toBe("--promotions 1 --p 2");
    expect(loopArgs(OPTIONS, START, "--device cpu --bucket b").args).toBe(
      "--promotions 1 --device cpu --bucket b",
    );
  });

  it("refuses the options of an older dashboard, which gives none", () => {
    const refused = { args: null, problem: "the dashboard gives no loop options: restart it" };
    expect(loopArgs([], {}, "--promotions 1")).toEqual(refused);
    expect(loopArgs(OPTIONS.slice(1), START, "")).toEqual(refused);
  });

  it("refuses no promotions, 0 or a part of one", () => {
    const problem = "--promotions must be a whole number of 1 or more";
    for (const promotions of [undefined, null, Number.NaN, 0, -1, 1.5]) {
      expect(loopArgs(OPTIONS, { ...START, promotions }, "")).toEqual({ args: null, problem });
    }
  });
});

import { describe, expect, it } from "vitest";
import {
  MAX_GAMES,
  MAX_SIMULATIONS,
  SERVER_MAX_GAMES,
  canStopTest,
  count,
  finalLoss,
  jobResult,
  komi,
  opponent,
  promotion,
  rating,
  rejections,
  strategies,
  testProblem,
  testResult,
  where,
} from "./evaluation";
import { generationRow, matchSummary, testJob, testLine, trainingSummary } from "./fixtures";
import { NONE } from "./format";
import type { TestForm } from "./types";

describe("evaluation", () => {
  it("gives a promotion match and its rejected attempts", () => {
    expect(promotion(matchSummary({ candidate_wins: 60, attempt: 2 }))).toBe(
      "60 of 100, attempt 2",
    );
    expect(promotion(null)).toBe(NONE);
    expect(rejections([matchSummary({ candidate_wins: 50, attempt: 1, promoted: false })])).toBe(
      "attempt 1: 50 of 100",
    );
    expect(rejections([])).toBe(NONE);
  });

  it("gives the losses of the last epoch, or none without training.json", () => {
    expect(finalLoss(generationRow().training)).toBe("policy 3.90, value 0.70");
    expect(finalLoss(null)).toBe(NONE);
    expect(finalLoss({ ...trainingSummary(), final_loss: null })).toBe(NONE);
  });

  it("gives counts, komi and ratings, none when missing", () => {
    expect(count(200)).toBe("200");
    expect(count(null)).toBe(NONE);
    expect(komi(5.5)).toBe("5.5");
    expect(komi(null)).toBe(NONE);
    expect(rating(123.4)).toBe("+123");
    expect(rating(0)).toBe("0");
    expect(rating(-12.6)).toBe("-13");
    expect(rating(null)).toBe(NONE);
    expect(rating(Number.POSITIVE_INFINITY)).toBe(NONE);
  });

  it("says where a generation is stored", () => {
    expect(where(generationRow({ local: true, bucket: true }))).toBe("local, bucket");
    expect(where(generationRow({ local: true, bucket: false }))).toBe("local only");
    expect(where(generationRow({ local: false, bucket: true }))).toBe("bucket only");
    expect(where(generationRow({ local: true, bucket: null }))).toBe("local (bucket not read)");
    expect(where(generationRow({ local: false, bucket: null }))).toBe(NONE);
  });

  it("names the opponent and the result of a test match", () => {
    expect(opponent({ generation: 0 })).toBe("generation 0");
    expect(opponent({ strategy: "closestToCenter" })).toBe("bot closestToCenter");
    expect(testResult(testLine())).toBe("7 of 10 against bot closestToCenter (engine)");
  });

  it("splits a list of strategies", () => {
    expect(strategies(" closestToCenter, ,maximizeOwnLiberties ")).toEqual([
      "closestToCenter",
      "maximizeOwnLiberties",
    ]);
    expect(strategies("")).toEqual([]);
  });

  it("refuses a test match that the store or the limits do not allow", () => {
    const limits = {
      local: [0, 2],
      strategies: ["random", "closestToCenter"],
      maxGames: MAX_GAMES,
      serverMaxGames: SERVER_MAX_GAMES,
      maxSimulations: MAX_SIMULATIONS,
    };
    const form: TestForm = {
      size: 5,
      generation: 2,
      opponent: { strategy: "closestToCenter" },
      games: 10,
      simulations: 200,
      played: "engine",
    };
    expect(testProblem(form, limits)).toBeNull();
    expect(testProblem({ ...form, opponent: { generation: 0 } }, limits)).toBeNull();
    expect(testProblem({ ...form, generation: 1 }, limits)).toBe(
      "generation 1 is not in the local store",
    );
    expect(testProblem({ ...form, opponent: { generation: 2 } }, limits)).toBe(
      "a generation cannot play itself",
    );
    expect(testProblem({ ...form, opponent: { generation: 1 } }, limits)).toBe(
      "generation 1 is not in the local store",
    );
    expect(testProblem({ ...form, opponent: { strategy: " " } }, limits)).toBe(
      "name the strategies of the bot",
    );
    expect(testProblem({ ...form, opponent: { strategy: "random,cheat" } }, limits)).toBe(
      "no strategy cheat",
    );
    expect(testProblem({ ...form, games: 9 }, limits)).toBe(
      "the games must be an even number from 2 to 1000",
    );
    expect(testProblem({ ...form, games: 12, played: "server" }, limits)).toBe(
      "the games must be an even number from 2 to 10",
    );
    const seed = "the seed must be a whole number from 0, or empty for one from the clock";
    expect(testProblem({ ...form, seed: Number("abc") }, limits)).toBe(seed);
    expect(testProblem({ ...form, seed: 1.5 }, limits)).toBe(seed);
    expect(testProblem({ ...form, seed: -1 }, limits)).toBe(seed);
    expect(testProblem({ ...form, seed: 7 }, limits)).toBeNull();
    expect(testProblem({ ...form, simulations: 0 }, limits)).toBe(
      "the simulations must be a whole number from 1 to 10000",
    );
  });

  it("stops only a test match that has not ended", () => {
    expect(canStopTest(testJob({ state: "queued" }))).toBe(true);
    expect(canStopTest(testJob({ state: "running" }))).toBe(true);
    expect(canStopTest(testJob({ state: "stopped" }))).toBe(false);
    expect(canStopTest(testJob({ state: "done" }))).toBe(false);
  });

  it("gives a test match's result, or its server games so far", () => {
    expect(jobResult(testJob({ result: testLine() }))).toBe(
      "7 of 10 against bot closestToCenter (engine)",
    );
    expect(jobResult(testJob())).toBe(NONE);
    const games = [
      { number: 0, game_id: "A", player_is_black: true, player_won: true, replay: "r" },
      { number: 1, game_id: "B", player_is_black: false, player_won: false, replay: "r" },
      { number: 2, game_id: "C", player_is_black: true, player_won: null, replay: "r" },
    ];
    expect(jobResult(testJob({ games }))).toBe("1 of 2 played");
  });
});

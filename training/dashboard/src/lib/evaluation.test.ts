import { describe, expect, it } from "vitest";
import {
  MAX_GAMES,
  MAX_SIMULATIONS,
  SERVER_MAX_GAMES,
  count,
  finalLoss,
  gains,
  generationZeroEnded,
  generationZeroText,
  jobResult,
  komi,
  offersGenerationZero,
  offersSeries,
  noLocalGenerationText,
  opponent,
  promotion,
  rating,
  recentGenerations,
  rejections,
  seriesText,
  strategies,
  testPlayer,
  testProblem,
  testResult,
  where,
} from "./evaluation";
import {
  generationRow,
  generationZeroJob,
  matchSummary,
  seriesView,
  sizeGenerations,
  testJob,
  testLine,
  trainingSummary,
  waitingJob,
} from "./fixtures";
import { NONE, isActive } from "./format";
import type { GenerationRow, TestForm, TestRequest } from "./types";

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

  it("gives the gains over knowing nothing, or none without held-out games", () => {
    expect(gains(trainingSummary({ policy_gain: 0.014, value_gain: -0.04 }))).toBe(
      "policy +0.01, value -0.04",
    );
    expect(gains(trainingSummary({ policy_gain: null }))).toBe(NONE);
    expect(gains(trainingSummary({ value_gain: null }))).toBe(NONE);
    expect(gains(null)).toBe(NONE);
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

  it("names a rejected candidate as the player of a test match", () => {
    expect(testPlayer(testLine({ player: 10 }))).toBe("10");
    expect(testPlayer(testLine({ player: 10, attempt: 8 }))).toBe("10-8");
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

  it("says what the bot series plays, or why it is not offered any more", () => {
    expect(seriesText(seriesView({ offer: 3 }))).toBe(
      "Generation 3 has not played the bot series (closestToCenter, onStarPoints, " +
        "prioritiseCapture; 10 games each at 100 simulations): it plays here only when you " +
        "start it.",
    );
    expect(seriesText(seriesView({ saturated: true }))).toContain("won 90% or more");
    expect(seriesText(seriesView())).toBeNull();
  });

  it("offers the series until a match of its bots is under way for the generation", () => {
    const series = seriesView({ offer: 3 });
    const request = (changes: Partial<TestRequest>): TestRequest => ({
      size: 11,
      player: 3,
      opponent: { strategy: "onStarPoints" },
      games: 10,
      simulations: 100,
      seed: 1,
      played: "engine",
      ...changes,
    });
    const under = (changes: Partial<TestRequest>, state: "running" | "done" = "running") =>
      testJob({ state, request: request(changes) });
    expect(offersSeries(series, [], 11)).toBe(true);
    expect(offersSeries(seriesView(), [], 11)).toBe(false);
    expect(offersSeries(series, [under({})], 11)).toBe(false);
    // a finished match, another size or generation, a generation as opponent, a bot outside the
    // series and a job without a request do not stop the offer
    const others = [
      under({}, "done"),
      under({ size: 9 }),
      under({ player: 2 }),
      under({ opponent: { generation: 0 } }),
      under({ opponent: { strategy: "random" } }),
      testJob({ request: null }),
    ];
    expect(offersSeries(series, others, 11)).toBe(true);
  });

  it("stops only a test match that has not ended", () => {
    const states = ["queued", "running", "stopped", "done"] as const;
    expect(states.map((state) => isActive(testJob({ state })))).toEqual([true, true, false, false]);
  });

  it("gives a test match's result, or its server games so far", () => {
    expect(jobResult(testJob({ result: testLine() }))).toBe(
      "7 of 10 against bot closestToCenter (engine)",
    );
    expect(jobResult(testJob())).toBe(NONE);
    const games = [
      {
        number: 0,
        game_id: "A",
        player_is_black: true,
        player_won: true,
        replay: "r",
      },
      {
        number: 1,
        game_id: "B",
        player_is_black: false,
        player_won: false,
        replay: "r",
      },
      {
        number: 2,
        game_id: "C",
        player_is_black: true,
        player_won: null,
        replay: "r",
      },
    ];
    expect(jobResult(testJob({ games }))).toBe("1 of 2 played");
  });

  it("offers to create generation 0 only for a size without one in the bucket", () => {
    expect(offersGenerationZero(sizeGenerations(), [])).toBe(true);
    const there = { local: false, bucket: true };
    expect(offersGenerationZero(sizeGenerations({ generation_zero: there }), [])).toBe(false);
    // a bucket that could not be read may have one
    const unknown = { local: false, bucket: null };
    expect(offersGenerationZero(sizeGenerations({ generation_zero: unknown }), [])).toBe(false);
    // one exported but not published yet is published by the next try
    const local = { local: true, bucket: false };
    expect(offersGenerationZero(sizeGenerations({ generation_zero: local }), [])).toBe(true);
  });

  it("does not offer it again while a job of the size creates it", () => {
    const size = sizeGenerations();
    expect(offersGenerationZero(size, [generationZeroJob()])).toBe(false);
    expect(offersGenerationZero(size, [generationZeroJob({ state: "queued" })])).toBe(false);
    expect(offersGenerationZero(size, [generationZeroJob({ size: 13 })])).toBe(true);
    // a failed one leaves the size to try again
    expect(offersGenerationZero(size, [generationZeroJob({ state: "failed" })])).toBe(true);
    expect(offersGenerationZero(size, [waitingJob({ size: 11 })])).toBe(true);
  });

  it("says what creating generation 0 does", () => {
    expect(generationZeroText(sizeGenerations())).toMatch(/exports it untrained .*komi 4\.5/);
    const local = sizeGenerations({
      size: 13,
      generation_zero: { local: true, bucket: false },
    });
    expect(generationZeroText(local)).toMatch(/size 13 is in the local store only/);
  });

  it("notices a generation 0 job that has ended", () => {
    const running = [generationZeroJob()];
    expect(generationZeroEnded(running, [generationZeroJob({ state: "done" })])).toBe(true);
    expect(generationZeroEnded(running, [generationZeroJob({ state: "failed" })])).toBe(true);
    expect(generationZeroEnded(running, running)).toBe(false);
    // one that was over already, or a launch that ended, is not news
    const done = [generationZeroJob({ state: "done" })];
    expect(generationZeroEnded(done, done)).toBe(false);
    const launch = [waitingJob({ state: "running" })];
    expect(generationZeroEnded(launch, [waitingJob({ state: "done" })])).toBe(false);
  });
});

describe("recentGenerations", () => {
  const rows = (count: number) =>
    Array.from({ length: count }, (_, generation) => ({ generation }) as GenerationRow);

  it("folds away all but the latest five", () => {
    const { older, recent } = recentGenerations(rows(8));
    expect(older.map((row) => row.generation)).toEqual([0, 1, 2]);
    expect(recent.map((row) => row.generation)).toEqual([3, 4, 5, 6, 7]);
  });

  it("folds away nothing of five or fewer", () => {
    expect(recentGenerations(rows(5))).toEqual({ older: [], recent: rows(5) });
    expect(recentGenerations([])).toEqual({ older: [], recent: [] });
  });
});

describe("noLocalGenerationText", () => {
  it("says how a generation of the bucket gets into the local store", () => {
    const bucketOnly = (generation: number) =>
      generationRow({ generation, local: false, bucket: true });
    const entry = sizeGenerations({
      generations: [bucketOnly(0), bucketOnly(1)],
    });
    expect(noLocalGenerationText(5, entry)).toBe(
      "no generation of size 5 in the local store, and test matches play only those. " +
        "The bucket has 2: starting a local run of size 5 (Local panel) copies them.",
    );
    const one = sizeGenerations({ generations: [bucketOnly(0)] });
    expect(noLocalGenerationText(5, one)).toContain("The bucket has 1 generation:");
  });

  it("points to generation 0 if the bucket has none either", () => {
    const text = noLocalGenerationText(5, undefined);
    expect(text).toContain('"create generation 0" in the Generations panel');
    expect(noLocalGenerationText(5, sizeGenerations())).toBe(text);
  });
});

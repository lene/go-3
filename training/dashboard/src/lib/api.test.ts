import { describe, expect, it } from "vitest";
import { Api, ApiError, REQUEST_HEADER, errorText } from "./api";

interface Call {
  input: string;
  init?: RequestInit;
}

function fakeFetch(status: number, body: unknown, calls: Call[] = []) {
  return async (input: string, init?: RequestInit) => {
    calls.push({ input, init });
    const text = typeof body === "string" ? body : JSON.stringify(body);
    return new Response(text, { status, statusText: status === 200 ? "OK" : "Bad" });
  };
}

describe("api", () => {
  it("gets the runs", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, { runs: [], now: "n", note: "x" }, calls));
    expect(await api.runs()).toEqual({ runs: [], now: "n", note: "x" });
    expect(calls[0].input).toBe("/api/runs");
    expect(calls[0].init?.method).toBeUndefined();
  });

  it("sends a change as JSON with the dashboard's header", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, { plan_id: "p" }, calls));
    await api.plan({ commit: "abcdef0", size: 9, hours: 18, loop_args: "--promotions 1", relaunches: 3 });
    const { input, init } = calls[0];
    expect(input).toBe("/api/launch/plan");
    expect(init?.method).toBe("POST");
    expect(init?.headers).toEqual({ "Content-Type": "application/json", [REQUEST_HEADER]: "1" });
    expect(JSON.parse(String(init?.body))).toEqual({
      commit: "abcdef0",
      size: 9,
      hours: 18,
      loop_args: "--promotions 1",
      relaunches: 3,
    });
  });

  it("starts a size's bot series with the dashboard's header", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, { size: 11, generation: 3, jobs: [] }, calls));
    expect((await api.startSeries(11)).generation).toBe(3);
    const { input, init } = calls[0];
    expect(input).toBe("/api/series/11");
    expect(init?.method).toBe("POST");
    expect(init?.headers).toEqual({ "Content-Type": "application/json", [REQUEST_HEADER]: "1" });
  });

  it("creates a size's generation 0 with the dashboard's header", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, { job_id: "j", kind: "generation 0" }, calls));
    expect((await api.createGenerationZero(11)).kind).toBe("generation 0");
    const { input, init } = calls[0];
    expect(input).toBe("/api/generations/11/zero");
    expect(init?.method).toBe("POST");
    expect(init?.headers).toEqual({ "Content-Type": "application/json", [REQUEST_HEADER]: "1" });
  });

  it("sends the spot bid of a launch as max_price_usd", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, { plan_id: "p" }, calls));
    const form = { commit: "", size: 9, hours: 18, loop_args: "", relaunches: 0, max_price_usd: 0.65 };
    await api.plan(form);
    expect(JSON.parse(String(calls[0].init?.body))).toEqual(form);
  });

  it("names each endpoint", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, {}, calls));
    await api.run("20261210T080000Z-9-be4b25e");
    await api.prices();
    await api.prices(true);
    await api.month();
    await api.defaults();
    await api.jobs();
    await api.confirm("p");
    await api.stop("r");
    await api.setRelaunches("r", 2);
    await api.startLocal({ size: 5, loop_args: "--promotions 1" });
    await api.cancelQueued("a/b");
    await api.branches();
    expect(calls.map((call) => `${call.init?.method ?? "GET"} ${call.input}`)).toEqual([
      "GET /api/runs/20261210T080000Z-9-be4b25e",
      "GET /api/prices",
      "POST /api/prices",
      "GET /api/month",
      "GET /api/defaults",
      "GET /api/jobs",
      "POST /api/launch/confirm",
      "POST /api/runs/r/stop",
      "POST /api/runs/r/relaunches",
      "POST /api/local",
      "POST /api/queue/a%2Fb/cancel",
      "GET /api/branches",
    ]);
    expect(JSON.parse(String(calls[6].init?.body))).toEqual({ plan_id: "p" });
    expect(JSON.parse(String(calls[8].init?.body))).toEqual({ count: 2 });
  });

  it("posts the monthly limit and answers the month", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, { month_limit_usd: 50 }, calls));
    expect(await api.setMonthLimit(50)).toEqual({ month_limit_usd: 50 });
    const { input, init } = calls[0];
    expect(`${init?.method} ${input}`).toBe("POST /api/month/limit");
    expect(init?.headers).toEqual({ "Content-Type": "application/json", [REQUEST_HEADER]: "1" });
    expect(JSON.parse(String(init?.body))).toEqual({ month_limit_usd: 50 });
  });

  it("names the endpoints of the generations and the test matches", async () => {
    const calls: Call[] = [];
    const api = new Api(fakeFetch(200, {}, calls));
    await api.generations();
    await api.tests();
    const form = {
      size: 5,
      generation: 2,
      opponent: { strategy: "closestToCenter" },
      games: 10,
      simulations: 200,
      played: "engine" as const,
    };
    await api.startTest(form);
    await api.stopTest("a/b");
    expect(calls.map((call) => `${call.init?.method ?? "GET"} ${call.input}`)).toEqual([
      "GET /api/generations",
      "GET /api/tests",
      "POST /api/tests",
      "POST /api/tests/a%2Fb/stop",
    ]);
    expect(JSON.parse(String(calls[2].init?.body))).toEqual(form);
  });

  it("raises the dashboard's refusal", async () => {
    const api = new Api(fakeFetch(502, { error: "the run reserves 10.93 USD" }));
    const failure = api.plan({ commit: "a", size: 9, hours: 16, loop_args: "", relaunches: 0 });
    await expect(failure).rejects.toThrow(new ApiError(502, "the run reserves 10.93 USD"));
  });

  it("raises the status of an answer that is not JSON", async () => {
    const api = new Api(fakeFetch(500, "<html>"));
    await expect(api.month()).rejects.toThrow("500 Bad");
  });

  it("gives the text of any error", () => {
    expect(errorText(new Error("no"))).toBe("no");
    expect(errorText("plain")).toBe("plain");
  });
});

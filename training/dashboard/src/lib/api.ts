// The calls of the training dashboard's API. A request that changes something carries the
// dashboard's header, which the server requires of every POST.

import type {
  Branches,
  Defaults,
  GenerationsView,
  Job,
  JobsView,
  LaunchForm,
  LocalForm,
  Month,
  Plan,
  Prices,
  RunDetail,
  RunsView,
  SeriesStarted,
  TestForm,
  TestJob,
  TestsView,
} from "./types";

export const REQUEST_HEADER = "X-Training-Dashboard";

export type Fetch = (input: string, init?: RequestInit) => Promise<Response>;

/** An answer of the API that is not a success, with the text the dashboard gave. */
export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function answer<T>(response: Response): Promise<T> {
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }
  if (!response.ok) {
    const error =
      typeof body === "object" && body !== null && "error" in body
        ? String((body as { error: unknown }).error)
        : `${response.status} ${response.statusText}`;
    throw new ApiError(response.status, error);
  }
  return body as T;
}

export class Api {
  private readonly fetcher: Fetch;

  constructor(fetcher: Fetch = (input, init) => fetch(input, init)) {
    this.fetcher = fetcher;
  }

  async get<T>(path: string): Promise<T> {
    return answer<T>(await this.fetcher(path, { headers: { Accept: "application/json" } }));
  }

  async post<T>(path: string, body: object = {}): Promise<T> {
    const response = await this.fetcher(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", [REQUEST_HEADER]: "1" },
      body: JSON.stringify(body),
    });
    return answer<T>(response);
  }

  runs(): Promise<RunsView> {
    return this.get("/api/runs");
  }

  run(runId: string): Promise<RunDetail> {
    return this.get(`/api/runs/${encodeURIComponent(runId)}`);
  }

  prices(refresh = false): Promise<Prices> {
    return refresh ? this.post("/api/prices") : this.get("/api/prices");
  }

  month(): Promise<Month> {
    return this.get("/api/month");
  }

  /** Writes the monthly limit, which the server checks; the month with the new limit. */
  setMonthLimit(usd: number): Promise<Month> {
    return this.post("/api/month/limit", { month_limit_usd: usd });
  }

  defaults(): Promise<Defaults> {
    return this.get("/api/defaults");
  }

  /** GitHub's branches of the repository, master first; the server asks GitHub every 5 min. */
  branches(): Promise<Branches> {
    return this.get("/api/branches");
  }

  jobs(): Promise<JobsView> {
    return this.get("/api/jobs");
  }

  plan(form: LaunchForm): Promise<Plan> {
    return this.post("/api/launch/plan", form);
  }

  confirm(planId: string): Promise<Job> {
    return this.post("/api/launch/confirm", { plan_id: planId });
  }

  cancelQueued(queueId: string): Promise<Job> {
    return this.post(`/api/queue/${encodeURIComponent(queueId)}/cancel`);
  }

  stop(runId: string): Promise<{ run_id: string; stop_requested_at: string }> {
    return this.post(`/api/runs/${encodeURIComponent(runId)}/stop`);
  }

  setRelaunches(runId: string, count: number): Promise<Record<string, unknown>> {
    return this.post(`/api/runs/${encodeURIComponent(runId)}/relaunches`, { count });
  }

  startLocal(form: LocalForm): Promise<{ run_id: string; pid: number }> {
    return this.post("/api/local", form);
  }

  generations(): Promise<GenerationsView> {
    return this.get("/api/generations");
  }

  /** Queues the export and publish of a size's generation 0, which the job list shows. */
  createGenerationZero(size: number): Promise<Job> {
    return this.post(`/api/generations/${encodeURIComponent(size)}/zero`);
  }

  /** Queues the bot series of the generation that a size's panel offers it for: one test match
   * per bot; the job list of the test matches shows them. */
  startSeries(size: number): Promise<SeriesStarted> {
    return this.post(`/api/series/${encodeURIComponent(size)}`);
  }

  tests(): Promise<TestsView> {
    return this.get("/api/tests");
  }

  startTest(form: TestForm): Promise<TestJob> {
    return this.post("/api/tests", form);
  }

  stopTest(jobId: string): Promise<TestJob> {
    return this.post(`/api/tests/${encodeURIComponent(jobId)}/stop`);
  }
}

/** The text of an error for the page. */
export function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

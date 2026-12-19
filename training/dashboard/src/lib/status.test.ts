import { describe, expect, it } from "vitest";
// the public status page, which Terraform uploads to the status bucket (status.tf)
import template from "../../../../infra/terraform/go3d-readonly/status/index.html?raw";
// the stack's variables, whose training_sizes default the page is uploaded with
import variables from "../../../../infra/terraform/go3d-readonly/variables.tf?raw";

// the template's placeholder of the training sizes, which status.tf fills in with jsonencode
const SIZES_PLACEHOLDER = "$" + "{training_sizes}";
/** The default of the variable training_sizes, which test_training_sizes.py pins to the list. */
function defaultSizes(): number[] {
  const found = /variable "training_sizes" \{[\s\S]*?default\s*=\s*(\[[^\]]*\])/.exec(variables);
  if (found === null) throw new Error("variables.tf has no default of training_sizes");
  return JSON.parse(found[1]) as number[];
}

const SIZES = defaultSizes();
// the page as Terraform uploads it with the default of its variable training_sizes
const page = template.replace(SIZES_PLACEHOLDER, JSON.stringify(SIZES));

/** The element of the size cards, with the data-sizes that the page has. */
function sizesElement(): Element {
  const found = /data-sizes="([^"]*)"/.exec(page);
  if (found === null) throw new Error("the page has no data-sizes");
  return { innerHTML: "", dataset: { sizes: found[1] } };
}

interface Element {
  innerHTML: string;
  dataset?: Record<string, string>;
}

interface StatusPage {
  sizesOf(element: Element): number[];
  STALE_SECONDS: number;
  sizeCard(size: number, status: unknown, now: number): string;
  monthCard(month: unknown): string;
  render(
    fetcher: (name: string) => Promise<Response>,
    sizes: Element,
    month: Element,
    now?: number,
  ): Promise<void>;
}

/** The text between the page's one `<tag>` and its `</tag>`, which the page has exactly once. */
function inline(tag: string): string {
  const open = `<${tag}>`;
  const start = page.indexOf(open);
  const end = page.indexOf(`</${tag}>`);
  expect(start).toBeGreaterThanOrEqual(0);
  expect(page.indexOf(open, start + 1)).toBe(-1);
  return page.slice(start + open.length, end);
}

/** The page's script, run without a document, as the functions it renders with. */
function statusPage(): StatusPage {
  const root: { go3dStatus?: StatusPage } = {};
  new Function("globalThis", inline("script"))(root);
  if (root.go3dStatus === undefined) throw new Error("the page's script defines no go3dStatus");
  return root.go3dStatus;
}

const RUNNING = {
  size: 5,
  updated: "2026-12-18T17:00:00Z",
  state: "running",
  stage: "self-play of generation 3, batch 2",
  progress: { done: 40, total: 200, unit: "games" },
  started: "2026-12-18T15:00:00Z",
  elapsed_seconds: 7500,
  deadline: "2026-12-19T00:00:00Z",
  latest_generation: 3,
  promotion: { wins: 61, games: 100 },
};

// a minute after RUNNING's update
const NOW = Date.parse("2026-12-18T17:01:00Z");

const MONTH = { month: "2026-12", counted_usd: 12.5, limit_usd: 30, as_of: "2026-12-18T17:01:00Z" };

describe("the status page", () => {
  it("takes its sizes from Terraform's template variable, outside its script", () => {
    expect(template).toContain(`data-sizes="${SIZES_PLACEHOLDER}"`);
    expect(inline("script")).not.toContain(SIZES_PLACEHOLDER);
    expect(statusPage().sizesOf(sizesElement())).toEqual(SIZES);
    expect(SIZES.length).toBeGreaterThan(0);
    // a page whose sizes are not a JSON list shows no size
    expect(statusPage().sizesOf({ innerHTML: "", dataset: { sizes: "5, 7" } })).toEqual([]);
    expect(statusPage().sizesOf({ innerHTML: "", dataset: { sizes: "{}" } })).toEqual([]);
  });

  it("loads no external script, style or font", () => {
    expect(page).not.toMatch(/<script[^>]*\ssrc=/);
    expect(page).not.toMatch(/<link[^>]*stylesheet/);
    expect(page).not.toMatch(/https?:\/\//);
  });

  it("allows only its own script and style, by their hashes", async () => {
    const hash = async (text: string) => {
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
      return `'sha256-${btoa(String.fromCodePoint(...new Uint8Array(digest)))}'`;
    };
    expect(page).not.toContain("unsafe-inline");
    expect(page).toContain(`script-src ${await hash(inline("script"))};`);
    expect(page).toContain(`style-src ${await hash(inline("style"))}"`);
  });

  it("renders a size's run and its latest generation", () => {
    const card = statusPage().sizeCard(5, RUNNING, NOW);
    for (const text of [
      "Size 5",
      "running",
      "self-play of generation 3, batch 2",
      "40 of 200 games",
      "2026-12-18 15:00 UTC",
      "2 h 05 min",
      "2026-12-19 00:00 UTC",
      "3 (won 61 of 100 games)",
    ]) {
      expect(card).toContain(text);
    }
  });

  it("renders a size before its first promotion", () => {
    const card = statusPage().sizeCard(
      7,
      { ...RUNNING, latest_generation: 0, promotion: null },
      NOW,
    );
    expect(card).toContain("0 (no promotion yet)");
  });

  it("escapes what the files hold", () => {
    const card = statusPage().sizeCard(5, { ...RUNNING, stage: "<img src=x>" }, NOW);
    expect(card).not.toContain("<img");
    expect(card).toContain("&#60;img");
  });

  it("says a status is stale once its writer left it twice its refresh interval", () => {
    const status = statusPage();
    // REFRESH_SECONDS of training/go3d_training/status.py, twice
    expect(status.STALE_SECONDS).toBe(2 * 600);
    const updated = Date.parse(RUNNING.updated);
    const fresh = status.sizeCard(5, RUNNING, updated + 1200 * 1000);
    expect(fresh).toContain(">running<");
    expect(fresh).not.toContain("stale");
    const old = status.sizeCard(5, RUNNING, updated + 1201 * 1000);
    expect(old).toContain("stale: running, no update since 2026-12-18 17:00 UTC");
    expect(status.sizeCard(5, { ...RUNNING, updated: null }, NOW)).toContain("no update since never");
  });

  it("renders the month against its limit", () => {
    const card = statusPage().monthCard(MONTH);
    for (const text of ["2026-12", "12.50 USD", "30.00 USD", "2026-12-18 17:01 UTC"]) {
      expect(card).toContain(text);
    }
  });

  it("shows no data for a missing file, per size and for the month", async () => {
    const status = statusPage();
    const files: Record<string, unknown> = { "5.json": RUNNING, "month.json": MONTH };
    const asked: string[] = [];
    const fetcher = async (name: string) => {
      asked.push(name);
      return name in files
        ? new Response(JSON.stringify(files[name]))
        : new Response("<Error>NoSuchKey</Error>", { status: 403 });
    };
    const sizes = sizesElement();
    const month = { innerHTML: "" };
    await status.render(fetcher, sizes, month, NOW);
    expect(asked.sort()).toEqual([...SIZES.map((size) => `${size}.json`), "month.json"].sort());
    const cards = sizes.innerHTML.split("</article>").filter((card) => card);
    expect(cards).toHaveLength(SIZES.length);
    expect(cards[0]).toContain("self-play of generation 3, batch 2");
    for (const card of cards.slice(1)) expect(card).toContain("no data");
    expect(month.innerHTML).toContain("12.50 USD");

    await status.render(async () => Promise.reject(new Error("offline")), sizes, month);
    expect(month.innerHTML).toContain("no data");
  });
});

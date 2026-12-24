// The strength charts of a size: rating, final loss and win rate against the bots over its
// generations, drawn as SVG lines by StrengthCharts.svelte.

import type { GenerationRow } from "./types";

export interface Point {
  generation: number;
  value: number;
}

export interface Chart {
  key: "rating" | "loss" | "win-rate";
  title: string;
  /** what the scale means, shown under the chart */
  explanation: string;
  points: Point[];
  /** how a value is written on the chart's axis and in a point's tooltip */
  format: (value: number) => string;
}

/** The chart's inner size and its padding, in SVG units. */
export const WIDTH = 240;
export const HEIGHT = 80;
export const PAD = 8;

const points = (rows: readonly GenerationRow[], value: (row: GenerationRow) => number | null) =>
  rows.flatMap((row) => {
    const v = value(row);
    return v === null || !Number.isFinite(v) ? [] : [{ generation: row.generation, value: v }];
  });

/** The three charts of a size's generations; a generation without a value is left out of a
 * chart's line, never drawn as 0. */
export function strengthCharts(rows: readonly GenerationRow[]): Chart[] {
  return [
    {
      key: "rating",
      title: "Rating",
      explanation:
        "Elo scale: 400 points between two players is 10 to 1 odds of winning, 0 is generation 0. " +
        "It is fitted again on every refresh over every promotion and test game.",
      points: points(rows, (row) => row.rating),
      format: (value) => `${value >= 0 ? "+" : ""}${Math.round(value)}`,
    },
    {
      key: "loss",
      title: "Final loss",
      explanation:
        "Policy loss plus value loss on the games trained on, in the last epoch of training: " +
        "lower is a better fit, but a loss is not strength, since the games change.",
      points: points(rows, (row) => row.training?.final_loss?.total ?? null),
      format: (value) => value.toFixed(2),
    },
    {
      key: "win-rate",
      title: "Win rate against the bots",
      explanation:
        "The share of its games against the series bots that the generation won; at 90% or " +
        "more against every bot the series is not offered any more.",
      points: points(rows, (row) => (row.bot_win_rate === null ? null : row.bot_win_rate * 100)),
      format: (value) => `${Math.round(value)}%`,
    },
  ];
}

/** The range of a chart's values on its y axis: the points' own, widened to a unit if all are
 * equal. */
export function valueRange(chart: Chart): { min: number; max: number } {
  const values = chart.points.map((point) => point.value);
  const min = Math.min(...values);
  const max = Math.max(...values);
  return max > min ? { min, max } : { min: min - 1, max: max + 1 };
}

/** What a chart's axes span, e.g. "+0 to +250 over generations 0 to 2"; empty without points. */
export function rangeText(chart: Chart): string {
  if (!chart.points.length) return "";
  const values = chart.points.map((point) => point.value);
  const low = chart.format(Math.min(...values));
  const high = chart.format(Math.max(...values));
  const first = chart.points[0].generation;
  const last = chart.points[chart.points.length - 1].generation;
  return `${low} to ${high} over generations ${first} to ${last}`;
}

/** The SVG coordinates of every point of a chart, the newest generation at the right. */
export function plotted(
  chart: Chart,
): { generation: number; value: number; x: number; y: number }[] {
  if (!chart.points.length) return [];
  const { min, max } = valueRange(chart);
  const first = chart.points[0].generation;
  const last = chart.points[chart.points.length - 1].generation;
  const across = last > first ? last - first : 1;
  return chart.points.map((point) => ({
    ...point,
    x:
      PAD +
      (last > first
        ? ((point.generation - first) / across) * (WIDTH - 2 * PAD)
        : (WIDTH - 2 * PAD) / 2),
    y: HEIGHT - PAD - ((point.value - min) / (max - min)) * (HEIGHT - 2 * PAD),
  }));
}

/** The line through the points of a chart as an SVG path, empty for fewer than two points. */
export function linePath(chart: Chart): string {
  const drawn = plotted(chart);
  if (drawn.length < 2) return "";
  return drawn
    .map((p, index) => `${index === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`)
    .join(" ");
}

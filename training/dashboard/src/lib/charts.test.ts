import { describe, expect, it } from "vitest";
import {
  HEIGHT,
  PAD,
  WIDTH,
  linePath,
  plotted,
  rangeText,
  strengthCharts,
  valueRange,
} from "./charts";
import { generationRow, trainingSummary } from "./fixtures";

const rows = [
  generationRow({
    generation: 0,
    rating: 0,
    training: null,
    bot_win_rate: null,
  }),
  generationRow({ generation: 1, rating: 100, bot_win_rate: 0.5 }),
  generationRow({ generation: 2, rating: 250, bot_win_rate: 0.9 }),
];

describe("charts", () => {
  it("makes a chart of rating, loss and win rate, leaving out generations without a value", () => {
    const [rating, loss, winRate] = strengthCharts(rows);
    expect(rating.points.map((p) => [p.generation, p.value])).toEqual([
      [0, 0],
      [1, 100],
      [2, 250],
    ]);
    expect(loss.points.map((p) => p.generation)).toEqual([1, 2]);
    expect(winRate.points.map((p) => [p.generation, p.value])).toEqual([
      [1, 50],
      [2, 90],
    ]);
  });

  it("leaves out a rating that is missing or not finite", () => {
    const [rating] = strengthCharts([
      generationRow({ generation: 0, rating: null }),
      generationRow({ generation: 1, rating: Number.POSITIVE_INFINITY }),
      generationRow({ generation: 2, rating: 5 }),
    ]);
    expect(rating.points).toEqual([{ generation: 2, value: 5 }]);
  });

  it("uses the total of the final loss", () => {
    const training = trainingSummary();
    const [, loss] = strengthCharts([generationRow({ training })]);
    expect(loss.points[0].value).toBe(training.final_loss?.total);
  });

  it("writes the values of each axis", () => {
    const [rating, loss, winRate] = strengthCharts(rows);
    expect([rating.format(123.4), rating.format(-12.6), rating.format(0)]).toEqual([
      "+123",
      "-13",
      "+0",
    ]);
    expect(loss.format(3.456)).toBe("3.46");
    expect(winRate.format(89.6)).toBe("90%");
  });

  it("says what the axes span, nothing for an empty chart", () => {
    const [rating] = strengthCharts(rows);
    expect(rangeText(rating)).toBe("+0 to +250 over generations 0 to 2");
    expect(rangeText(strengthCharts([generationRow({ rating: null })])[0])).toBe("");
  });

  it("explains each scale", () => {
    for (const chart of strengthCharts(rows)) expect(chart.explanation).not.toBe("");
  });

  it("plots the oldest generation at the left and the highest value at the top", () => {
    const [rating] = strengthCharts(rows);
    const [first, , last] = plotted(rating);
    expect([first.x, last.x]).toEqual([PAD, WIDTH - PAD]);
    expect([first.y, last.y]).toEqual([HEIGHT - PAD, PAD]);
    expect(linePath(rating)).toBe(`M${PAD}.0,${HEIGHT - PAD}.0 L120.0,46.4 L232.0,8.0`);
  });

  it("draws one point in the middle and no line, and nothing for none", () => {
    const [one] = strengthCharts([generationRow({ generation: 3, rating: 7 })]);
    expect(plotted(one).map((p) => p.x)).toEqual([WIDTH / 2]);
    expect(linePath(one)).toBe("");
    const [none] = strengthCharts([generationRow({ rating: null })]);
    expect(plotted(none)).toEqual([]);
    expect(linePath(none)).toBe("");
  });

  it("widens a range of equal values to a unit", () => {
    const [flat] = strengthCharts([
      generationRow({ generation: 1, rating: 5 }),
      generationRow({ generation: 2, rating: 5 }),
    ]);
    expect(valueRange(flat)).toEqual({ min: 4, max: 6 });
    expect(plotted(flat).map((p) => p.y)).toEqual([HEIGHT / 2, HEIGHT / 2]);
  });
});

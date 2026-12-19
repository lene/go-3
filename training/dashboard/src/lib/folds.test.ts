import { describe, expect, it } from "vitest";
import { isOpen, remember } from "./folds.svelte";

describe("folds", () => {
  it("uses the fallback until the operator toggles a fold, then the choice made", () => {
    expect(isOpen("a")).toBe(false);
    expect(isOpen("a", true)).toBe(true);
    const toggled = (open: boolean) => ({ currentTarget: { open } }) as never;
    remember("a")(toggled(true));
    expect(isOpen("a")).toBe(true);
    remember("a")(toggled(false));
    expect(isOpen("a", true)).toBe(false);
  });

  it("keeps the folds apart", () => {
    remember("b")({ currentTarget: { open: true } } as never);
    expect(isOpen("c")).toBe(false);
  });
});

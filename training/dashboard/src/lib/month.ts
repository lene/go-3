// The Month panel's edit of the monthly limit, apart from the panel: the server checks the value
// and answers why it refuses one, which the panel shows.

import { type Api, errorText } from "./api";
import type { Month } from "./types";

export type MonthLimitSave = { month: Month; error: null } | { month: null; error: string };

/** Saves the limit an input holds (null when it is empty): the month with the new limit, or the
 * reason it was not written. */
export async function saveMonthLimit(api: Api, value: number | null): Promise<MonthLimitSave> {
  if (value === null || !Number.isFinite(value)) {
    return { month: null, error: "the monthly limit must be a number" };
  }
  try {
    return { month: await api.setMonthLimit(value), error: null };
  } catch (failure) {
    return { month: null, error: errorText(failure) };
  }
}

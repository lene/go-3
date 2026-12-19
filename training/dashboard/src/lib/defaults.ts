// The served defaults (/api/defaults), which hold the training sizes: the page has no list of
// its own, so it asks again on each refresh until it has them, and says why it has none.

import { errorText } from "./api";
import type { Defaults } from "./types";

export interface DefaultsState {
  defaults: Defaults | null;
  /** Why the last request for the defaults failed, while the page has none. */
  error: string | null;
}

export const NO_DEFAULTS: DefaultsState = { defaults: null, error: null };

/** The state after asking for the defaults if `state` has none yet; one it has is kept. */
export async function loadDefaults(
  state: DefaultsState,
  request: () => Promise<Defaults>,
): Promise<DefaultsState> {
  if (state.defaults) return state;
  try {
    return { defaults: await request(), error: null };
  } catch (failure) {
    return { defaults: null, error: errorText(failure) };
  }
}

/** What a form shows where its size select would be, while the defaults are missing. */
export function missingSizesText(error: string | null): string {
  return error ? `no sizes, the defaults did not load: ${error}` : "loading the sizes…";
}

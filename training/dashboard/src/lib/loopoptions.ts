// The loop arguments of the launch and local forms: a number field per loop option of the
// defaults (`/api/defaults` `loop_options`), and an "advanced" free text for the others.

import type { LoopOption } from "./types";

/** The option a form always sends, which the loop requires. */
export const PROMOTIONS = "promotions";

/** The value of a required field that a form starts with: one promotion. */
export const FIRST_VALUE = 1;

/** A form's field values by option name. An emptied field (null, undefined or NaN) and one left
 * out keep the default. */
export type LoopValues = Record<string, number | null | undefined>;

/** The loop arguments of a form, or why the page refuses them. */
export type LoopArgs = { args: string; problem: null } | { args: null; problem: string };

/** An option without a default is required: always sent, a whole number of 1 or more. */
function required(option: LoopOption): boolean {
  return option.default === null;
}

/** The values of a form whose fields start at their defaults, a required one at FIRST_VALUE; the
 * values entered stay. */
export function startValues(options: readonly LoopOption[], values: LoopValues): LoopValues {
  const start = options.map((option) => [option.name, option.default ?? FIRST_VALUE]);
  return { ...Object.fromEntries(start), ...values };
}

/** The fields' option of a `--flag` of the advanced text: the one it names, or the one it
 * abbreviates, as the loop's parser reads an abbreviation, if it abbreviates only one. */
function fieldOf(flag: string, options: readonly LoopOption[]): LoopOption | undefined {
  const exact = options.find((option) => option.option === flag);
  if (exact) return exact;
  const abbreviated = options.filter((option) => option.option.startsWith(flag));
  return abbreviated.length === 1 ? abbreviated[0] : undefined;
}

/** The first option of the fields that the advanced text gives too, by its `--flag` or
 * `--flag=value`. */
function givenTwice(options: readonly LoopOption[], advanced: string): LoopOption | undefined {
  return advanced
    .split(/\s+/)
    .filter((word) => /^--[^=]/.test(word))
    .map((word) => fieldOf(word.split("=")[0], options))
    .find((option) => option !== undefined);
}

/** The loop arguments of a form: refused without the promotions among the options, as an older
 * dashboard process gives them; the required options, the fields that differ from their
 * defaults, then the advanced text; refused if a required field is not 1 or more or an option
 * is a field and in the advanced text. The server checks the rest. */
export function loopArgs(
  options: readonly LoopOption[],
  values: LoopValues,
  advanced: string,
): LoopArgs {
  if (!options.some((option) => option.name === PROMOTIONS)) {
    return refused("the dashboard gives no loop options: restart it");
  }
  const missing = options.find((option) => required(option) && !isCount(values[option.name]));
  if (missing) return refused(`${missing.option} must be a whole number of 1 or more`);
  const twice = givenTwice(options, advanced);
  if (twice) return refused(`${twice.option} is a field and in the advanced text`);
  const fields = options.flatMap((option) => {
    const value = values[option.name];
    const entered = typeof value === "number" && !Number.isNaN(value);
    const changed = required(option) || (entered && value !== option.default);
    return changed ? [`${option.option} ${value}`] : [];
  });
  const args = [...fields, advanced.trim()].filter((part) => part !== "").join(" ");
  return { args, problem: null };
}

function isCount(value: number | null | undefined): boolean {
  return typeof value === "number" && Number.isInteger(value) && value >= 1;
}

function refused(problem: string): LoopArgs {
  return { args: null, problem };
}

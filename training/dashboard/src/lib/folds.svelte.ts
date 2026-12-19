// Which folds (<details>) the operator has opened or closed, kept apart from the elements, so
// that an element a refresh makes again comes back as it was left. A fold the operator has not
// touched has its own default.

const choices = $state<Record<string, boolean>>({});

/** Whether the fold `key` is open: the operator's choice, else `fallback`. */
export function isOpen(key: string, fallback = false): boolean {
  return choices[key] ?? fallback;
}

/** The toggle handler of the fold `key`, which remembers what the operator chose. */
export function remember(key: string) {
  return (event: Event & { currentTarget: HTMLDetailsElement }) => {
    choices[key] = event.currentTarget.open;
  };
}

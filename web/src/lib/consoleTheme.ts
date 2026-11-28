/** Console colour theme: a per-browser display preference, stored locally and never sent anywhere. */
export type ConsoleTheme = 'dark' | 'light'

const KEY = 'akesis.console.theme'

export function readTheme(): ConsoleTheme {
  try {
    return localStorage.getItem(KEY) === 'light' ? 'light' : 'dark'
  } catch {
    return 'dark'
  }
}

/** Scoped to the console: Console clears it on unmount so the public site stays dark. */
export function applyTheme(theme: ConsoleTheme | null): void {
  if (theme) document.documentElement.dataset.consoleTheme = theme
  else delete document.documentElement.dataset.consoleTheme
}

export function saveTheme(theme: ConsoleTheme): void {
  try {
    localStorage.setItem(KEY, theme)
  } catch {
    // Private mode: the choice lasts for this page only.
  }
  applyTheme(theme)
}

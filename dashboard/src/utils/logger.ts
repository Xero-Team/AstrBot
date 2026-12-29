/**
 * Dashboard logging entry point.
 *
 * Development builds forward debug, log, and warn output to the browser
 * console. Production builds keep only `error` output so diagnostic logging
 * stays out of deployed dashboards.
 */
export const logger = {
  debug(...args: unknown[]): void {
    if (import.meta.env.DEV) {
      console.debug(...args);
    }
  },
  log(...args: unknown[]): void {
    if (import.meta.env.DEV) {
      console.log(...args);
    }
  },
  warn(...args: unknown[]): void {
    if (import.meta.env.DEV) {
      console.warn(...args);
    }
  },
  error(...args: unknown[]): void {
    console.error(...args);
  },
};

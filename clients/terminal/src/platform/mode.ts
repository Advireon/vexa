/** Terminal mode — the deployment profile of the workbench.
 *
 *  `NEXT_PUBLIC_TERMINAL_MODE=meetings` ships a MEETINGS-ONLY terminal: only the meetings list,
 *  the meeting/canvas tabs, and the API-tokens surface register; the agent surfaces (chat,
 *  workspace, routines, sessions) and their commands never register, and the server proxy
 *  refuses agent-api paths (see src/app/api/proxyMode.ts) so no agent traffic is possible.
 *  Unset (the default) keeps every surface.
 *
 *  NEXT_PUBLIC_* is inlined into the client bundle at BUILD time (like NEXT_PUBLIC_GA_MEASUREMENT_ID)
 *  — it is the build's DEFAULT shape. Between the full workbench and the minutes product the browser
 *  may carry an override (`setTerminalMode`, offered to instance admins), read on the next page load:
 *  both are shapes of the same bundle with no server-side gate between them. A meetings build has
 *  real server gates and ignores the override. Read via functions (not module constants) so the
 *  server-side proxy and tests observe the env at call time.
 */
export function meetingsOnly(): boolean {
  return process.env.NEXT_PUBLIC_TERMINAL_MODE === "meetings";
}

/** The browser's chosen shape: `"minutes"` or `"full"`; null when unset or unreadable (server, locked storage). */
export const MODE_OVERRIDE_KEY = "vexa.terminalMode";
export type TerminalModeChoice = "minutes" | "full";

function modeOverride(): TerminalModeChoice | null {
  if (typeof window === "undefined") return null;
  try {
    const v = window.localStorage.getItem(MODE_OVERRIDE_KEY);
    return v === "minutes" || v === "full" ? v : null;
  } catch {
    return null;
  }
}

/** `NEXT_PUBLIC_TERMINAL_MODE=minutes` (or the browser override) ships the MINUTES terminal — the
 *  product a participant meets after clicking a link in an extract email. Three surfaces register
 *  and no more: the rooms list (a room's README is its index), the meetings list, and the right-rail
 *  chat scoped to the room in view. Routines, tasks, entity browsers, the token panels, the settings
 *  hub and the admin panel never register.
 *
 *  This is a SHAPE, not a fork: every surface is the same module the full workbench registers.
 *  A different product is a different registered set. */
export function minutesOnly(): boolean {
  if (meetingsOnly()) return false;
  const o = modeOverride();
  if (o) return o === "minutes";
  return process.env.NEXT_PUBLIC_TERMINAL_MODE === "minutes";
}

/** Choose the shape this browser loads next. Choosing the build's own default clears the override.
 *  Takes effect on reload — surfaces register at load — so the caller reloads. */
export function setTerminalMode(to: TerminalModeChoice): void {
  const buildDefault: TerminalModeChoice = process.env.NEXT_PUBLIC_TERMINAL_MODE === "minutes" ? "minutes" : "full";
  try {
    if (to === buildDefault) window.localStorage.removeItem(MODE_OVERRIDE_KEY);
    else window.localStorage.setItem(MODE_OVERRIDE_KEY, to);
  } catch { /* locked-down storage: the build default stays */ }
}

/** True when the workbench is running a reduced product profile of any kind. */
export function reducedMode(): boolean {
  return meetingsOnly() || minutesOnly();
}

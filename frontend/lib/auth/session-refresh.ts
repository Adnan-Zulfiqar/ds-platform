import type { AuthResponse } from "@/types/api";

/**
 * Renewing the session, and deciding what a failed renewal means.
 *
 * Two rules live here because getting either wrong signs people out for no
 * reason:
 *
 * * **Only the server can end a session.** A renewal answered 401 or 403 means
 *   the refresh token is gone, expired or revoked. Anything else (a 5xx, a
 *   429, a timeout, no network) says nothing about the session, only that the
 *   question could not be answered. Treating those as "signed out" used to
 *   send people to the login page every time the API was briefly unreachable.
 * * **One renewal at a time, across tabs.** Every tab shares the refresh
 *   cookie, and each renewal replaces it. Two tabs renewing at once both send
 *   the same token; the server tolerates that for a few seconds and treats it
 *   as theft after that. The Web Locks API makes the tabs take turns, so the
 *   second one sends the cookie the first one just received.
 *
 * This module has no imports beyond types so it can be tested without a
 * browser, an HTTP client or the environment.
 */

export type RefreshOutcome =
  | { kind: "refreshed"; response: AuthResponse }
  /** The server refused the refresh token: the session is over. */
  | { kind: "rejected" }
  /** No verdict could be obtained: the session must be kept. */
  | { kind: "unavailable" };

/** The name every tab of this origin contends on. */
export const REFRESH_LOCK_NAME = "droppilot:session-refresh";

export const SERVICE_UNAVAILABLE_MESSAGE =
  "The service is temporarily unavailable. You have not been signed out. Please try again in a moment.";

/**
 * What a failed renewal says about the session.
 *
 * `null` is a failure with no HTTP response at all. The list of statuses that
 * end a session is deliberately closed: a status this code has never heard of
 * keeps the session, because wrongly keeping it costs one more failed request
 * and wrongly ending it costs the user their work.
 */
export function classifyRefreshFailure(status: number | null): "rejected" | "unavailable" {
  return status === 401 || status === 403 ? "rejected" : "unavailable";
}

/** The part of `navigator.locks` this module needs. */
export interface LockManagerLike {
  request<T>(name: string, callback: () => Promise<T>): Promise<T>;
}

function browserLocks(): LockManagerLike | null {
  if (typeof navigator === "undefined" || !("locks" in navigator)) return null;
  return navigator.locks as unknown as LockManagerLike;
}

/**
 * Run `task` while holding a lock shared by every tab of this origin.
 *
 * Falls back to running `task` unlocked where Web Locks does not exist
 * (insecure origins, older browsers) or the lock cannot be taken. That is
 * safe, not merely convenient: the server's rotation grace covers two
 * simultaneous renewals, so the lock only makes the collision rarer.
 *
 * The lock is held for one HTTP call, which the client's own timeout bounds,
 * so a hung tab cannot block the others indefinitely; a closed tab releases it
 * at once.
 */
export async function withCrossTabLock<T>(
  task: () => Promise<T>,
  locks: LockManagerLike | null = browserLocks(),
): Promise<T> {
  if (locks === null) return task();

  let started = false;
  try {
    return await locks.request(REFRESH_LOCK_NAME, () => {
      started = true;
      return task();
    });
  } catch (error) {
    // Once the task ran, the failure is the task's own and running it a
    // second time would send a second renewal.
    if (started) throw error;
    return task();
  }
}

export interface SessionRefresherOptions {
  /** Performs the exchange. Rejects with whatever the HTTP client throws. */
  exchange: () => Promise<AuthResponse>;
  /** The HTTP status of a rejected exchange, or `null` when there was none. */
  statusOf: (error: unknown) => number | null;
  onRefreshed: (response: AuthResponse) => void;
  onRejected: () => void;
  locks?: LockManagerLike | null;
}

/**
 * Build the one function a tab uses to renew its session.
 *
 * **Single-flight within the tab.** A dashboard fires several requests at
 * once; when the access token has expired they all receive 401 together and
 * must share one renewal instead of each starting its own.
 */
export function createSessionRefresher(
  options: SessionRefresherOptions,
): () => Promise<RefreshOutcome> {
  let inFlight: Promise<RefreshOutcome> | null = null;

  async function run(): Promise<RefreshOutcome> {
    try {
      const response = await withCrossTabLock(
        options.exchange,
        options.locks === undefined ? browserLocks() : options.locks,
      );
      options.onRefreshed(response);
      return { kind: "refreshed", response };
    } catch (error) {
      if (classifyRefreshFailure(options.statusOf(error)) === "rejected") {
        options.onRejected();
        return { kind: "rejected" };
      }
      return { kind: "unavailable" };
    }
  }

  return () => {
    inFlight ??= run().finally(() => {
      inFlight = null;
    });
    return inFlight;
  };
}

import { describe, expect, it } from "vitest";

import {
  classifyRefreshFailure,
  createSessionRefresher,
  REFRESH_LOCK_NAME,
  withCrossTabLock,
  type LockManagerLike,
} from "@/lib/auth/session-refresh";
import type { AuthResponse } from "@/types/api";

const RESPONSE = { tokens: { accessToken: "access", expiresIn: 900 } } as AuthResponse;

class HttpFailure extends Error {
  constructor(readonly status: number | null) {
    super(`status ${status}`);
  }
}

const statusOf = (error: unknown) => (error instanceof HttpFailure ? error.status : null);

/** One lock shared by every "tab" in a test: holders run strictly in turn. */
function sharedLocks(): LockManagerLike & { names: string[] } {
  let tail: Promise<unknown> = Promise.resolve();
  const names: string[] = [];
  return {
    names,
    request<T>(name: string, callback: () => Promise<T>): Promise<T> {
      names.push(name);
      const result = tail.then(callback);
      tail = result.catch(() => undefined);
      return result;
    },
  };
}

function tab(overrides: {
  exchange: () => Promise<AuthResponse>;
  locks?: LockManagerLike | null;
}) {
  const events: string[] = [];
  const refresh = createSessionRefresher({
    exchange: overrides.exchange,
    statusOf,
    onRefreshed: () => events.push("refreshed"),
    onRejected: () => events.push("rejected"),
    locks: overrides.locks ?? null,
  });
  return { refresh, events };
}

describe("what a failed renewal means", () => {
  it.each([401, 403])("ends the session on a real %i", (status) => {
    expect(classifyRefreshFailure(status)).toBe("rejected");
  });

  it.each([500, 502, 503, 504, 429, 408, 400, 404, 418])(
    "keeps the session on %i",
    (status) => {
      expect(classifyRefreshFailure(status)).toBe("unavailable");
    },
  );

  it("keeps the session when there was no response at all", () => {
    expect(classifyRefreshFailure(null)).toBe("unavailable");
  });
});

describe("renewing the session", () => {
  it("reports the new tokens", async () => {
    const { refresh, events } = tab({ exchange: async () => RESPONSE });

    expect(await refresh()).toEqual({ kind: "refreshed", response: RESPONSE });
    expect(events).toEqual(["refreshed"]);
  });

  it("ends the session when the server refuses the refresh token", async () => {
    const { refresh, events } = tab({
      exchange: async () => {
        throw new HttpFailure(401);
      },
    });

    expect(await refresh()).toEqual({ kind: "rejected" });
    expect(events).toEqual(["rejected"]);
  });

  it.each([503, null])("keeps the session when the answer is %s", async (status) => {
    const { refresh, events } = tab({
      exchange: async () => {
        throw new HttpFailure(status);
      },
    });

    expect(await refresh()).toEqual({ kind: "unavailable" });
    expect(events).toEqual([]);
  });

  it("shares one renewal between simultaneous callers in a tab", async () => {
    let calls = 0;
    const { refresh } = tab({
      exchange: async () => {
        calls += 1;
        return RESPONSE;
      },
    });

    await Promise.all([refresh(), refresh(), refresh()]);

    expect(calls).toBe(1);
  });

  it("renews again after an outage instead of remembering the failure", async () => {
    let healthy = false;
    const { refresh } = tab({
      exchange: async () => {
        if (!healthy) throw new HttpFailure(503);
        return RESPONSE;
      },
    });

    expect((await refresh()).kind).toBe("unavailable");
    healthy = true;
    expect((await refresh()).kind).toBe("refreshed");
  });
});

describe("two tabs renewing at the same moment", () => {
  it("take turns, so the second sends the cookie the first received", async () => {
    const locks = sharedLocks();
    // The browser's cookie jar and the server's rotation, reduced to a
    // counter: each exchange must present the cookie currently in the jar.
    let cookie = 1;
    const presented: number[] = [];
    const exchange = async () => {
      const sent = cookie;
      await new Promise((resolve) => setTimeout(resolve, 5));
      presented.push(sent);
      cookie = sent + 1;
      return RESPONSE;
    };

    const first = tab({ exchange, locks });
    const second = tab({ exchange, locks });
    const outcomes = await Promise.all([first.refresh(), second.refresh()]);

    expect(outcomes.map((outcome) => outcome.kind)).toEqual(["refreshed", "refreshed"]);
    expect(presented).toEqual([1, 2]);
    expect(locks.names).toEqual([REFRESH_LOCK_NAME, REFRESH_LOCK_NAME]);
  });

  it("without the lock both send the same cookie, which the server grace covers", async () => {
    let cookie = 1;
    const presented: number[] = [];
    const exchange = async () => {
      const sent = cookie;
      await new Promise((resolve) => setTimeout(resolve, 5));
      presented.push(sent);
      cookie = sent + 1;
      return RESPONSE;
    };

    await Promise.all([tab({ exchange }).refresh(), tab({ exchange }).refresh()]);

    expect(presented).toEqual([1, 1]);
  });
});

describe("the cross-tab lock", () => {
  it("runs the task unlocked when the lock cannot be taken", async () => {
    const broken: LockManagerLike = {
      request: async () => {
        throw new Error("SecurityError");
      },
    };

    expect(await withCrossTabLock(async () => "done", broken)).toBe("done");
  });

  it("does not run the task twice when the task itself fails", async () => {
    let runs = 0;
    const task = async () => {
      runs += 1;
      throw new HttpFailure(503);
    };

    await expect(withCrossTabLock(task, sharedLocks())).rejects.toBeInstanceOf(HttpFailure);
    expect(runs).toBe(1);
  });
});

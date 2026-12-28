import { describe, expect, it } from "vitest";

import {
  awaitConfirmation,
  confirmFromListing,
  isPublishOutcomeUnknown,
  listingForStore,
  resultFromListing,
  unconfirmedMessage,
} from "@/lib/woocommerce-publish";
import type { StoreListing } from "@/types/api";

/**
 * Scenario tests for an unanswered WooCommerce publish. Each listing is a
 * payload `GET /drafts/{id}/listings` can return.
 */

function listing(overrides: Partial<StoreListing> = {}): StoreListing {
  return {
    id: "l1",
    storeId: "woo-1",
    productId: "p1",
    externalProductId: "4821",
    externalHandle: null,
    externalGraphqlId: null,
    shopDomain: null,
    storefrontUrl: "https://shop.example/product/lamp",
    adminUrl: "https://shop.example/wp-admin/post.php?post=4821&action=edit",
    onlineStorePublished: true,
    status: "synced",
    lastSyncedAt: "2026-12-24T09:00:00Z",
    lastError: null,
    publishedAt: "2026-12-24T09:00:00Z",
    lastFailedSyncAt: null,
    ...overrides,
  };
}

const noWait = async () => undefined;

describe("which failures say nothing about the store", () => {
  it("a timeout or dropped connection", () => {
    expect(isPublishOutcomeUnknown({ status: null, code: "timeout" })).toBe(true);
    expect(isPublishOutcomeUnknown({ status: null, code: "network_error" })).toBe(true);
  });

  it.each([502, 504, 524])("a proxy that stopped waiting (%i)", (status) => {
    expect(isPublishOutcomeUnknown({ status, code: "http_error" })).toBe(true);
  });

  it("not a gateway status the API sent with its own error code", () => {
    expect(isPublishOutcomeUnknown({ status: 502, code: "woocommerce_rejected" })).toBe(false);
  });

  it.each([
    [409, "conflict"],
    [422, "validation_error"],
    [400, "http_error"],
    [500, "internal_error"],
    [503, "service_unavailable"],
    [429, "rate_limit_exceeded"],
  ])("not a real answer from the API (%i %s)", (status, code) => {
    expect(isPublishOutcomeUnknown({ status, code })).toBe(false);
  });
});

describe("confirming from the listing", () => {
  it("a first publish is confirmed once its listing exists", () => {
    const now = listing();
    expect(confirmFromListing(null, now)).toEqual({ kind: "confirmed", listing: now });
  });

  it("a first publish is not confirmed while there is no listing", () => {
    expect(confirmFromListing(null, null)).toEqual({ kind: "unknown" });
  });

  it("a listing in an error state confirms nothing", () => {
    expect(confirmFromListing(null, listing({ status: "error" }))).toEqual({ kind: "unknown" });
  });

  it("a republish is never confirmed by a newer sync time", () => {
    // The price-and-stock push moves `lastSyncedAt` too, so a changed
    // timestamp does not show that the publish was applied.
    const before = listing({ lastSyncedAt: "2026-12-24T09:00:00Z" });
    const now = listing({ lastSyncedAt: "2026-12-24T09:05:00Z" });
    expect(confirmFromListing(before, now)).toEqual({ kind: "unknown" });
  });

  it("only the chosen store's listing counts", () => {
    const other = listing({ id: "l2", storeId: "woo-2" });
    expect(listingForStore([other], "woo-1")).toBeNull();
    expect(listingForStore([other, listing()], "woo-1")?.id).toBe("l1");
  });
});

describe("waiting for the listing after an unanswered publish", () => {
  it("confirms when the listing appears on a later read", async () => {
    const reads: StoreListing[][] = [[], [], [listing()]];
    let waits = 0;

    const outcome = await awaitConfirmation(null, "woo-1", {
      readListings: async () => reads.shift() ?? [],
      wait: async () => {
        waits += 1;
      },
    });

    expect(outcome.kind).toBe("confirmed");
    expect(waits).toBe(2);
  });

  it("gives up as unknown, not as failed, when the window closes", async () => {
    let reads = 0;

    const outcome = await awaitConfirmation(null, "woo-1", {
      readListings: async () => {
        reads += 1;
        return [];
      },
      wait: noWait,
      attempts: 4,
    });

    expect(outcome).toEqual({ kind: "unknown" });
    expect(reads).toBe(4);
  });

  it("keeps asking when a listing read fails", async () => {
    let reads = 0;

    const outcome = await awaitConfirmation(null, "woo-1", {
      readListings: async () => {
        reads += 1;
        if (reads < 3) throw new Error("unreachable");
        return [listing()];
      },
      wait: noWait,
    });

    expect(outcome.kind).toBe("confirmed");
  });

  it("does not wait at all for a republish, which it could never confirm", async () => {
    let reads = 0;

    const outcome = await awaitConfirmation(listing(), "woo-1", {
      readListings: async () => {
        reads += 1;
        return [listing({ lastSyncedAt: "2026-12-24T10:00:00Z" })];
      },
      wait: noWait,
    });

    expect(outcome).toEqual({ kind: "unknown" });
    expect(reads).toBe(0);
  });
});

describe("what the merchant is told when nothing could be confirmed", () => {
  it.each([
    ["a first publish", null],
    ["a publish whose earlier state could not be read", undefined],
    ["a republish", listing()],
  ])("%s is never called failed, and repeating it is called safe", (_name, before) => {
    const message = unconfirmedMessage(before);

    expect(message).not.toMatch(/fail/i);
    expect(message).toMatch(/never creates a second one/);
  });

  it("a republish is told the product is still in the store", () => {
    expect(unconfirmedMessage(listing())).toMatch(/still in WooCommerce/);
    expect(unconfirmedMessage(null)).not.toMatch(/still in WooCommerce/);
  });
});

describe("the result rebuilt from the listing", () => {
  it("reports a live product as published, with its links", () => {
    const result = resultFromListing(listing(), { asDraft: false });

    expect(result.message).toBe("Published to WooCommerce product 4821.");
    expect(result.listingId).toBe("l1");
    expect(result.storefrontUrl).toBe("https://shop.example/product/lamp");
    expect(result.updated).toBe(false);
  });

  it("reports a WooCommerce draft as saved, not published", () => {
    const result = resultFromListing(
      listing({ onlineStorePublished: false, storefrontUrl: null }),
      { asDraft: true },
    );

    expect(result.message).toBe("Saved to WooCommerce as draft product 4821.");
    expect(result.onlineStorePublished).toBe(false);
  });

  it("does not call a product live when the store did not say so", () => {
    const result = resultFromListing(listing({ onlineStorePublished: null }), {
      asDraft: false,
    });

    expect(result.message).not.toMatch(/^Published/);
  });
});

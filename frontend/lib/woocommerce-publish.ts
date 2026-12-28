import type { ShopifyPublishResult, StoreListing } from "@/types/api";

/**
 * What to do when a WooCommerce publish gets no answer.
 *
 * Publishing to WooCommerce runs inside the web request, and WordPress
 * downloads every product image before it answers. Production, 1,116
 * publishes: median 18.9 s, 95th percentile 30.0 s, longest 140 s. The
 * client's general 30-second timeout gave up on one in five of them, and the
 * editor reported a failure for products that were then created.
 *
 * Two rules follow, and they are kept here as plain functions so they can be
 * tested without a browser:
 *
 * * this one call waits much longer than the others;
 * * "no answer" is not "failed". The listing the server records on success is
 *   read back, and only what it shows is claimed.
 */

/**
 * How long the browser waits for this one call.
 *
 * Above the reverse proxy's limit for the route (180 s in
 * `nginx/conf.d/default.conf`), so when something gives up it is the proxy,
 * with a status that can be told apart from a network failure.
 */
export const WOOCOMMERCE_PUBLISH_TIMEOUT_MS = 200_000;

/** Listing re-reads after an unanswered publish: every 5 s for two minutes. */
export const CONFIRM_INTERVAL_MS = 5_000;
export const CONFIRM_ATTEMPTS = 24;

/** The code of the error raised when the outcome could not be established. */
export const PUBLISH_UNCONFIRMED = "publish_unconfirmed";

/**
 * Statuses a proxy answers with when it stopped waiting for the API: nginx
 * (502, 504) and Cloudflare (520 to 524). The API itself never sends these.
 */
const GATEWAY_STATUSES = new Set([502, 504, 520, 521, 522, 523, 524]);

/**
 * Whether a failed publish says nothing about what happened on the store.
 *
 * True for no response at all (timeout, connection dropped) and for a
 * gateway status without the API's error envelope. `http_error` is the code
 * the client assigns when the body carried none, which is how a proxy's
 * error page is told apart from an error the API chose to send: a 503 the
 * API sent with its own code is a real answer and is shown as one.
 */
export function isPublishOutcomeUnknown(error: {
  status: number | null;
  code: string;
}): boolean {
  if (error.status === null) return true;
  return GATEWAY_STATUSES.has(error.status) && error.code === "http_error";
}

/** The listing of one product on one store, or `null` when there is none. */
export function listingForStore(
  listings: readonly StoreListing[],
  storeId: string,
): StoreListing | null {
  return listings.find((listing) => listing.storeId === storeId) ?? null;
}

export type PublishConfirmation =
  /** The server recorded the listing: the publish completed. */
  | { kind: "confirmed"; listing: StoreListing }
  /** Nothing can be concluded from the listing yet, or at all. */
  | { kind: "unknown" };

/**
 * Decide, from the listing alone, whether an unanswered publish completed.
 *
 * Only a **first** publish can be confirmed this way. The server writes the
 * listing row in the same transaction that finishes the publish, so a row
 * that was absent before and is present now is proof.
 *
 * A republish cannot: the row already existed, and its `lastSyncedAt` is
 * also moved by the price-and-stock push that a save queues seconds before a
 * publish. Reading a changed timestamp as "your update was applied" would
 * sometimes be false, so it is reported as unknown. Nothing is lost in that
 * case: the product is already on the store and publishing again updates it.
 */
export function confirmFromListing(
  before: StoreListing | null,
  now: StoreListing | null,
): PublishConfirmation {
  if (before === null && now !== null && now.status === "synced") {
    return { kind: "confirmed", listing: now };
  }
  return { kind: "unknown" };
}

/**
 * The publish result the server would have returned, rebuilt from the
 * listing it recorded. The message wording matches the API's.
 */
export function resultFromListing(
  listing: StoreListing,
  options: { asDraft: boolean },
): ShopifyPublishResult {
  const id = listing.externalProductId;
  let message: string;
  if (listing.onlineStorePublished === true) {
    message = `Published to WooCommerce product ${id}.`;
  } else if (options.asDraft) {
    message = `Saved to WooCommerce as draft product ${id}.`;
  } else {
    message = `Sent to WooCommerce product ${id}; it is not on the storefront yet.`;
  }
  return {
    message,
    listingId: listing.id,
    externalProductId: id,
    externalHandle: listing.externalHandle,
    externalGraphqlId: listing.externalGraphqlId,
    shopDomain: listing.shopDomain,
    storefrontUrl: listing.storefrontUrl,
    adminUrl: listing.adminUrl,
    onlineStorePublished: listing.onlineStorePublished,
    // Confirmation is only possible for a listing that did not exist before.
    updated: false,
    contentSource: listing.contentSource,
    contentVersionId: listing.contentVersionId,
  };
}

/** After this long without an answer the editor says the wait is normal. */
export const SLOW_NOTICE_AFTER_MS = 25_000;

export const SLOW_MESSAGE =
  "Still publishing. Your store downloads every product image before it answers, which can take a few minutes. Please keep this page open.";

export const CHECKING_MESSAGE =
  "The store has not answered yet. Checking whether the product was created…";

const SAFE_TO_REPEAT =
  "Publishing again is safe: it updates the same product and never creates a second one.";

/**
 * What to tell the merchant when the outcome could not be established.
 *
 * `before` is the listing as it was before the publish: `null` for none,
 * `undefined` when it could not be read. None of the three says "failed",
 * because nothing showed that it did.
 */
export function unconfirmedMessage(before: StoreListing | null | undefined): string {
  if (before === null) {
    return `We could not confirm this publish: the store did not answer in time and the product is not listed here yet. It may still appear. Check your WooCommerce products before trying again. ${SAFE_TO_REPEAT}`;
  }
  if (before === undefined) {
    return `We could not confirm this publish: the store did not answer in time. Check the listing status below and your WooCommerce products before trying again. ${SAFE_TO_REPEAT}`;
  }
  return `We could not confirm this update: the store did not answer in time. Your product is still in WooCommerce, either as it was or with these changes. ${SAFE_TO_REPEAT}`;
}

export interface ConfirmDeps {
  /** Reads the product's listings. May reject; a failed read is retried. */
  readListings: () => Promise<readonly StoreListing[]>;
  wait: (ms: number) => Promise<void>;
  attempts?: number;
  intervalMs?: number;
}

/**
 * Re-read the listing until it proves the publish completed or the window
 * closes. Never rejects: a listing read that fails is one lost attempt, and
 * running out of attempts is the answer "unknown".
 */
export async function awaitConfirmation(
  before: StoreListing | null,
  storeId: string,
  deps: ConfirmDeps,
): Promise<PublishConfirmation> {
  // A republish can never be confirmed from the listing (see above), so
  // making the merchant watch a spinner for two minutes would buy nothing.
  if (before !== null) return { kind: "unknown" };

  const attempts = deps.attempts ?? CONFIRM_ATTEMPTS;
  const intervalMs = deps.intervalMs ?? CONFIRM_INTERVAL_MS;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (attempt > 0) await deps.wait(intervalMs);
    try {
      const listings = await deps.readListings();
      const outcome = confirmFromListing(before, listingForStore(listings, storeId));
      if (outcome.kind === "confirmed") return outcome;
    } catch {
      // The API being briefly unreachable is why we are here; keep asking.
    }
  }
  return { kind: "unknown" };
}

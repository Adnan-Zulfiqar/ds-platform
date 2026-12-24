import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";

import { ApiError, apiClient } from "@/lib/api-client";
import {
  awaitConfirmation,
  CHECKING_MESSAGE,
  isPublishOutcomeUnknown,
  listingForStore,
  PUBLISH_UNCONFIRMED,
  resultFromListing,
  SLOW_MESSAGE,
  SLOW_NOTICE_AFTER_MS,
  unconfirmedMessage,
  WOOCOMMERCE_PUBLISH_TIMEOUT_MS,
} from "@/lib/woocommerce-publish";
import { toListParams } from "@/services/list-query";
import type {
  DraftPricingApplyPayload,
  DraftPricingWorkspace,
  ListQuery,
  Page,
  Product,
  ProductDetail,
  ProductUpdatePayload,
  SeoScore,
  ShopifyPublishResult,
  StoreListing,
} from "@/types/api";

/**
 * Draft product data access (Product Workspace / Draft Editor).
 *
 * Drafts are the same product aggregate as Products, filtered server-side to
 * rows without a synced channel listing.
 */

export const draftKeys = {
  all: ["drafts"] as const,
  lists: () => [...draftKeys.all, "list"] as const,
  list: (query: ListQuery) => [...draftKeys.lists(), query] as const,
  details: () => [...draftKeys.all, "detail"] as const,
  detail: (id: string) => [...draftKeys.details(), id] as const,
  pricing: (id: string) => [...draftKeys.all, "pricing", id] as const,
  listings: (id: string) => [...draftKeys.all, "listings", id] as const,
  seoScore: (id: string) => [...draftKeys.all, "seo-score", id] as const,
};

async function fetchDrafts(query: ListQuery): Promise<Page<Product>> {
  const { data } = await apiClient.get<Page<Product>>("/drafts", {
    params: toListParams(query),
  });
  return data;
}

export function useDrafts(
  query: ListQuery = {},
): UseQueryResult<Page<Product>> {
  return useQuery({
    queryKey: draftKeys.list(query),
    queryFn: () => fetchDrafts(query),
    // A search, sort or page change keeps the current rows on screen until
    // the next page arrives instead of collapsing the table to a skeleton.
    placeholderData: keepPreviousData,
  });
}

/**
 * Exported for the editor's conflict path, which must read the server's
 * copy without touching the query cache (a cached write could disturb the
 * draft the merchant is still editing).
 */
export async function fetchDraft(id: string): Promise<ProductDetail> {
  const { data } = await apiClient.get<ProductDetail>(`/drafts/${id}`);
  return data;
}

export interface PublishDraftPayload {
  productId: string;
  storeId: string;
  /** The version the merchant saw; the server refuses a stale one (UX-L2B). */
  expectedUpdatedAt: string;
  replaceAiContent?: boolean;
  /** WooCommerce only: create the product with WooCommerce's own `draft`
   * status instead of putting it on the storefront. */
  asDraft?: boolean;
}

/**
 * Publish a saved draft to one channel's store. A plain function, not a
 * mutation hook: the editor sequences it after its own save and owns the
 * result state, and nothing in the query cache describes a publish.
 */
export async function publishDraft(
  channel: "shopify" | "ebay" | "woocommerce",
  payload: PublishDraftPayload,
  options: PublishDraftOptions = {},
): Promise<ShopifyPublishResult> {
  if (channel === "woocommerce") {
    return publishToWooCommerce(payload, options);
  }
  const { data } = await apiClient.post<ShopifyPublishResult>(
    `/integrations/${channel}/publish`,
    payload,
  );
  return data;
}

export interface PublishDraftOptions {
  /** WooCommerce only: called with a plain-language note while the publish
   * is slow or its outcome is being checked. Never an error. */
  onProgress?: (message: string) => void;
}

async function fetchDraftListings(productId: string): Promise<StoreListing[]> {
  const { data } = await apiClient.get<StoreListing[]>(`/drafts/${productId}/listings`);
  return data;
}

/**
 * Publish to WooCommerce, where no answer is not a failure.
 *
 * The publish runs inside the request and can take minutes (see
 * `lib/woocommerce-publish.ts` for the measurements), so this call waits
 * longer than the client's general timeout. If it still gets no answer, the
 * listing the server records on success is read back: when that proves the
 * product was created, the result is returned as if the request had answered.
 * Otherwise an error with code `publish_unconfirmed` is raised, which says
 * the outcome is unknown, not that it failed.
 *
 * The request is never repeated from here. The server would handle a repeat
 * correctly (it takes the product's row lock, then looks the product up by
 * its listing and by SKU before creating anything), but a second run while
 * WordPress is still working on the first is exactly the pressure this
 * avoids.
 */
async function publishToWooCommerce(
  payload: PublishDraftPayload,
  options: PublishDraftOptions,
): Promise<ShopifyPublishResult> {
  // Read before publishing: afterwards it is too late to tell a listing this
  // publish made from one that was already there. `undefined` = unreadable.
  let before: StoreListing | null | undefined;
  try {
    before = listingForStore(await fetchDraftListings(payload.productId), payload.storeId);
  } catch {
    before = undefined;
  }

  const slowNotice = setTimeout(
    () => options.onProgress?.(SLOW_MESSAGE),
    SLOW_NOTICE_AFTER_MS,
  );
  try {
    const { data } = await apiClient.post<ShopifyPublishResult>(
      "/integrations/woocommerce/publish",
      payload,
      { timeout: WOOCOMMERCE_PUBLISH_TIMEOUT_MS },
    );
    return data;
  } catch (error) {
    if (!(error instanceof ApiError) || !isPublishOutcomeUnknown(error)) {
      throw error;
    }
    clearTimeout(slowNotice);
    if (before === null) {
      options.onProgress?.(CHECKING_MESSAGE);
      const outcome = await awaitConfirmation(before, payload.storeId, {
        readListings: () => fetchDraftListings(payload.productId),
        wait: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
      });
      if (outcome.kind === "confirmed") {
        return resultFromListing(outcome.listing, { asDraft: payload.asDraft === true });
      }
    }
    throw new ApiError({
      code: PUBLISH_UNCONFIRMED,
      message: unconfirmedMessage(before),
      status: null,
    });
  } finally {
    clearTimeout(slowNotice);
  }
}

export function useDraft(id: string): UseQueryResult<ProductDetail> {
  return useQuery({
    queryKey: draftKeys.detail(id),
    queryFn: () => fetchDraft(id),
    enabled: Boolean(id),
  });
}

function invalidateDraftWorkspace(
  queryClient: ReturnType<typeof useQueryClient>,
  productId?: string,
) {
  // String keys avoid a circular import with `services/products`.
  void queryClient.invalidateQueries({ queryKey: draftKeys.all });
  void queryClient.invalidateQueries({ queryKey: ["products"] });
  if (productId) {
    void queryClient.invalidateQueries({
      queryKey: draftKeys.detail(productId),
    });
  }
}

/** PATCH merchant-editable fields on a draft (Save Draft). */
export function useUpdateDraft(productId: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (payload: ProductUpdatePayload) => {
      const { data } = await apiClient.patch<ProductDetail>(
        `/drafts/${productId}`,
        payload,
      );
      return data;
    },
    onSuccess: () => {
      invalidateDraftWorkspace(queryClient, productId);
    },
  });
}

/** Refresh supplier snapshot for a draft (cost/stock/variants). */
export function useRefreshDraft(productId: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async () => {
      const { data } = await apiClient.post<ProductDetail>(
        `/drafts/${productId}/refresh`,
      );
      return data;
    },
    onSuccess: () => {
      invalidateDraftWorkspace(queryClient, productId);
    },
  });
}

export function useReorderDraftImages(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (imageIds: string[]) => {
      const { data } = await apiClient.patch<ProductDetail>(
        `/drafts/${productId}/images/reorder`,
        { imageIds },
      );
      return data;
    },
    onSuccess: () => invalidateDraftWorkspace(queryClient, productId),
  });
}

export function useAddDraftImage(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload: { url: string; altText?: string | null }) => {
      const { data } = await apiClient.post<ProductDetail>(
        `/drafts/${productId}/images`,
        payload,
      );
      return data;
    },
    onSuccess: () => invalidateDraftWorkspace(queryClient, productId),
  });
}

export function useUpdateDraftImage(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      imageId,
      altText,
    }: {
      imageId: string;
      altText: string | null;
    }) => {
      const { data } = await apiClient.patch<ProductDetail>(
        `/drafts/${productId}/images/${imageId}`,
        { altText },
      );
      return data;
    },
    onSuccess: () => invalidateDraftWorkspace(queryClient, productId),
  });
}

export function useRemoveDraftImage(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (imageId: string) => {
      const { data } = await apiClient.delete<ProductDetail>(
        `/drafts/${productId}/images/${imageId}`,
      );
      return data;
    },
    onSuccess: () => invalidateDraftWorkspace(queryClient, productId),
  });
}

export function useUpdateDraftVariant(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      variantId,
      ...payload
    }: {
      variantId: string;
      label?: string | null;
      merchantSku?: string | null;
      sellPrice?: string | null;
      compareAtPrice?: string | null;
      imageUrl?: string | null;
      isEnabled?: boolean;
    }) => {
      const { data } = await apiClient.patch<ProductDetail>(
        `/drafts/${productId}/variants/${variantId}`,
        payload,
      );
      return data;
    },
    onSuccess: () => invalidateDraftWorkspace(queryClient, productId),
  });
}

/** Switch every variant of a draft (or the listed ones) on or off in one
 * request: a draft can carry hundreds of variants. */
export function useSetDraftVariantsEnabled(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (input: { enabled: boolean; variantIds?: string[] }) => {
      const { data } = await apiClient.patch<ProductDetail>(
        `/drafts/${productId}/variants`,
        input,
      );
      return data;
    },
    onSuccess: () => invalidateDraftWorkspace(queryClient, productId),
  });
}

export function useDraftPricing(
  productId: string,
): UseQueryResult<DraftPricingWorkspace> {
  return useQuery({
    queryKey: draftKeys.pricing(productId),
    queryFn: async () => {
      const { data } = await apiClient.get<DraftPricingWorkspace>(
        `/drafts/${productId}/pricing`,
      );
      return data;
    },
    enabled: Boolean(productId),
  });
}

export function usePreviewDraftPricing(productId: string) {
  return useMutation({
    mutationFn: async (payload: DraftPricingApplyPayload) => {
      const { data } = await apiClient.post<DraftPricingWorkspace>(
        `/drafts/${productId}/pricing/preview`,
        payload,
      );
      return data;
    },
  });
}

export function useApplyDraftPricing(productId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (payload: DraftPricingApplyPayload) => {
      const { data } = await apiClient.post<DraftPricingWorkspace>(
        `/drafts/${productId}/pricing/apply`,
        payload,
      );
      return data;
    },
    onSuccess: () => {
      invalidateDraftWorkspace(queryClient, productId);
      void queryClient.invalidateQueries({
        queryKey: draftKeys.pricing(productId),
      });
    },
  });
}

export function useDraftListings(
  productId: string,
): UseQueryResult<StoreListing[]> {
  return useQuery({
    queryKey: draftKeys.listings(productId),
    queryFn: () => fetchDraftListings(productId),
    enabled: Boolean(productId),
    // Listing status is shown as "unavailable" with an explicit Try again
    // when this fails; silent retries would delay that truth and hide the
    // failure behind a spinner (selectively integrated from the reviewed
    // historical UX-L2C change, UX-L2D-GATE-04).
    retry: false,
    // Show cached status at once, then confirm it against the server.
    refetchOnMount: "always",
  });
}

export function useDraftSeoScore(
  productId: string,
): UseQueryResult<SeoScore> {
  return useQuery({
    queryKey: draftKeys.seoScore(productId),
    queryFn: async () => {
      const { data } = await apiClient.get<SeoScore>(
        `/drafts/${productId}/seo-score`,
      );
      return data;
    },
    enabled: Boolean(productId),
  });
}

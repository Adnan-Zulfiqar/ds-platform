import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";

import { apiClient } from "@/lib/api-client";
import { draftKeys } from "@/services/drafts";
import { productKeys } from "@/services/products";

/**
 * Category batch import: browse an AliExpress category 25 at a time and
 * upload a page of it to a WooCommerce store as WooCommerce drafts.
 *
 * The category listing (`aliexpress.ds.text.search`) has never been seen
 * answering live. When AliExpress refuses it the API answers
 * `CATEGORY_SEARCH_UNAVAILABLE`, and the page offers a supplier feed through
 * the same endpoint instead.
 */

/** The API's stable code for "AliExpress would not list this category". */
export const CATEGORY_SEARCH_UNAVAILABLE = "aliexpress_category_search_unavailable";

/** Fixed by the API: one page, and the most one upload may hold. */
export const CATEGORY_IMPORT_PAGE_SIZE = 25;

export interface SupplierCategory {
  id: number;
  name: string;
  parentId: number | null;
}

export interface CategoryProduct {
  externalId: string;
  title: string | null;
  imageUrl: string | null;
  price: string | null;
  currency: string | null;
  orders: number | null;
  rating: string | null;
  alreadyUploaded: boolean;
  productId: string | null;
}

export interface CategoryProductPage {
  items: CategoryProduct[];
  page: number;
  pageSize: number;
  hasNext: boolean;
  source: "category" | "feed";
}

export type CategoryImportItemState =
  | "queued"
  | "processing"
  | "uploaded"
  | "needs_attention"
  | "failed"
  | "skipped";

export interface CategoryImportItem {
  externalId: string;
  title: string | null;
  imageUrl: string | null;
  state: CategoryImportItemState;
  productId: string | null;
  storeProductId: string | null;
  adminUrl: string | null;
  errorCode: string | null;
  errorMessage: string | null;
}

export interface CategoryImportBatch {
  batchId: string;
  storeId: string;
  total: number;
  completed: number;
  finished: boolean;
  items: CategoryImportItem[];
}

/** What to list: a category, or (the fallback) a feed. Never both. */
export type CategoryListingSource =
  | { kind: "category"; categoryId: number }
  | { kind: "feed"; feedName: string };

export interface CategoryImportChoice {
  externalId: string;
  title: string | null;
  imageUrl: string | null;
}

export const categoryImportKeys = {
  all: ["category-import"] as const,
  categories: () => [...categoryImportKeys.all, "categories"] as const,
  feeds: () => [...categoryImportKeys.all, "feeds"] as const,
  listings: () => [...categoryImportKeys.all, "products"] as const,
  listing: (storeId: string, source: CategoryListingSource, page: number) =>
    [...categoryImportKeys.listings(), storeId, source, page] as const,
  batch: (batchId: string) => [...categoryImportKeys.all, "batch", batchId] as const,
};

export function useSupplierCategories(): UseQueryResult<SupplierCategory[]> {
  return useQuery({
    queryKey: categoryImportKeys.categories(),
    queryFn: async () => {
      const { data } = await apiClient.get<SupplierCategory[]>(
        "/products/category-import/categories",
      );
      return data;
    },
    // AliExpress's category tree changes rarely, and each read is a
    // supplier call on the workspace's quota.
    staleTime: 60 * 60 * 1000,
  });
}

export function useSupplierFeeds(enabled: boolean): UseQueryResult<string[]> {
  return useQuery({
    queryKey: categoryImportKeys.feeds(),
    queryFn: async () => {
      const { data } = await apiClient.get<string[]>("/products/category-import/feeds");
      return data;
    },
    enabled,
    staleTime: 60 * 60 * 1000,
  });
}

export function useCategoryProducts(
  storeId: string | null,
  source: CategoryListingSource | null,
  page: number,
): UseQueryResult<CategoryProductPage> {
  return useQuery({
    queryKey:
      storeId && source
        ? categoryImportKeys.listing(storeId, source, page)
        : [...categoryImportKeys.listings(), "idle"],
    queryFn: async () => {
      const { data } = await apiClient.get<CategoryProductPage>(
        "/products/category-import/products",
        {
          params: {
            storeId,
            page,
            ...(source?.kind === "category"
              ? { categoryId: source.categoryId }
              : { feedName: source?.feedName }),
          },
        },
      );
      return data;
    },
    enabled: Boolean(storeId && source),
    // "Next 25" keeps the current rows on screen until the next ones arrive.
    placeholderData: keepPreviousData,
    // A refusal is AliExpress's answer, not a blip; asking again three times
    // only delays the feed fallback.
    retry: false,
  });
}

export function useStartCategoryImport() {
  return useMutation({
    mutationFn: async (payload: { storeId: string; items: CategoryImportChoice[] }) => {
      const { data } = await apiClient.post<CategoryImportBatch>(
        "/products/category-import/batches",
        payload,
      );
      return data;
    },
  });
}

/**
 * One batch's progress, polled while any product is still being worked on.
 * When it finishes, the listing ("Already uploaded") and the draft and
 * product lists are stale, so they are invalidated here, once.
 */
export function useCategoryImportBatch(
  batchId: string | null,
): UseQueryResult<CategoryImportBatch> {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: batchId
      ? categoryImportKeys.batch(batchId)
      : [...categoryImportKeys.all, "batch", "idle"],
    queryFn: async () => {
      const { data } = await apiClient.get<CategoryImportBatch>(
        `/products/category-import/batches/${batchId}`,
      );
      if (data.finished) {
        void queryClient.invalidateQueries({ queryKey: categoryImportKeys.listings() });
        void queryClient.invalidateQueries({ queryKey: draftKeys.all });
        void queryClient.invalidateQueries({ queryKey: productKeys.all });
      }
      return data;
    },
    enabled: Boolean(batchId),
    refetchInterval: (query) => (query.state.data?.finished ? false : 2000),
    refetchIntervalInBackground: false,
  });
}

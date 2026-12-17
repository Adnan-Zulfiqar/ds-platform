"use client";

import { useMemo, useState } from "react";
import Link from "next/link";
import { Loader2, PackageSearch, Store as StoreIcon } from "lucide-react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { ErrorState } from "@/components/ui/error-state";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api-client";
import { useAuth } from "@/providers/auth-provider";
import {
  CATEGORY_IMPORT_PAGE_SIZE,
  CATEGORY_SEARCH_UNAVAILABLE,
  type CategoryImportChoice,
  type CategoryImportItem,
  type CategoryImportItemState,
  type CategoryListingSource,
  type CategoryProduct,
  useCategoryImportBatch,
  useCategoryProducts,
  useStartCategoryImport,
  useSupplierCategories,
  useSupplierFeeds,
} from "@/services/category-import";
import { useWooCommerceStores } from "@/services/integrations";

const SELECT_CLASS =
  "flex h-11 min-h-11 w-full rounded-md border border-input bg-background px-3 text-sm";

const STATE_LABEL: Record<CategoryImportItemState, string> = {
  queued: "Waiting",
  processing: "Working",
  uploaded: "Uploaded as draft",
  needs_attention: "Imported, not uploaded",
  failed: "Not imported",
  skipped: "Already uploaded",
};

const STATE_VARIANT: Record<
  CategoryImportItemState,
  "secondary" | "success" | "warning" | "destructive" | "outline"
> = {
  queued: "secondary",
  processing: "secondary",
  uploaded: "success",
  needs_attention: "warning",
  failed: "destructive",
  skipped: "outline",
};

function formatPrice(product: CategoryProduct): string {
  if (product.price === null) return "—";
  return product.currency ? `${product.price} ${product.currency}` : product.price;
}

function ProgressRow({ item }: { item: CategoryImportItem }) {
  return (
    <li
      className="flex flex-wrap items-start justify-between gap-3 border-b py-3 last:border-b-0"
      data-testid={`category-import-result-${item.externalId}`}
    >
      <div className="min-w-0 flex-1">
        <p className="truncate text-sm font-medium">{item.title ?? item.externalId}</p>
        {item.errorMessage ? (
          <p className="mt-1 text-sm text-muted-foreground">{item.errorMessage}</p>
        ) : null}
        <div className="mt-1 flex flex-wrap gap-3 text-sm">
          {item.productId ? (
            <Link className="underline" href={`/drafts/${item.productId}`}>
              Open the draft
            </Link>
          ) : null}
          {item.adminUrl ? (
            <a className="underline" href={item.adminUrl} target="_blank" rel="noreferrer">
              Open in WordPress
            </a>
          ) : null}
        </div>
      </div>
      <Badge variant={STATE_VARIANT[item.state]}>{STATE_LABEL[item.state]}</Badge>
    </li>
  );
}

/**
 * The whole "From a category" flow. Server state (categories, the listed
 * page, the batch's progress) lives in React Query; this component holds
 * only what the merchant has chosen on screen.
 */
export function CategoryImport() {
  const { hasRole } = useAuth();
  const canUpload = hasRole("owner") || hasRole("admin");

  const stores = useWooCommerceStores();
  const connected = useMemo(
    () => (stores.data ?? []).filter((store) => store.status === "connected"),
    [stores.data],
  );
  const [chosenStoreId, setChosenStoreId] = useState<string | null>(null);
  const store = connected.find((item) => item.id === chosenStoreId) ?? connected[0] ?? null;

  const categories = useSupplierCategories();
  const [parentId, setParentId] = useState<number | null>(null);
  const [childId, setChildId] = useState<number | null>(null);
  const [feedName, setFeedName] = useState<string | null>(null);
  const [useFeed, setUseFeed] = useState(false);
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<Map<string, CategoryImportChoice>>(new Map());
  const [batchId, setBatchId] = useState<string | null>(null);

  const parents = useMemo(
    () =>
      (categories.data ?? [])
        .filter((category) => category.parentId === null)
        .sort((a, b) => a.name.localeCompare(b.name)),
    [categories.data],
  );
  const children = useMemo(
    () =>
      (categories.data ?? [])
        .filter((category) => parentId !== null && category.parentId === parentId)
        .sort((a, b) => a.name.localeCompare(b.name)),
    [categories.data, parentId],
  );

  const categoryId = childId ?? parentId;
  const source: CategoryListingSource | null = useFeed
    ? feedName
      ? { kind: "feed", feedName }
      : null
    : categoryId !== null
      ? { kind: "category", categoryId }
      : null;

  const listing = useCategoryProducts(store?.id ?? null, source, page);
  const searchUnavailable =
    !useFeed &&
    listing.error instanceof ApiError &&
    listing.error.code === CATEGORY_SEARCH_UNAVAILABLE;
  const feeds = useSupplierFeeds(useFeed || searchUnavailable);

  const start = useStartCategoryImport();
  const batch = useCategoryImportBatch(batchId);
  const running = Boolean(batchId) && !batch.data?.finished;

  function resetListing() {
    setPage(1);
    setSelected(new Map());
  }

  function toggle(product: CategoryProduct) {
    setSelected((current) => {
      const next = new Map(current);
      if (next.has(product.externalId)) {
        next.delete(product.externalId);
      } else if (next.size < CATEGORY_IMPORT_PAGE_SIZE) {
        next.set(product.externalId, {
          externalId: product.externalId,
          title: product.title,
          imageUrl: product.imageUrl,
        });
      }
      return next;
    });
  }

  function upload() {
    if (!store || selected.size === 0) return;
    start.mutate(
      { storeId: store.id, items: [...selected.values()] },
      {
        onSuccess: (created) => {
          setBatchId(created.batchId);
          setSelected(new Map());
        },
      },
    );
  }

  if (stores.isLoading) return <Skeleton className="h-40 w-full" />;
  if (stores.isError) {
    return (
      <ErrorState
        title="Your stores could not be loaded"
        onRetry={() => void stores.refetch()}
      />
    );
  }
  if (!store) {
    return (
      <EmptyState
        icon={StoreIcon}
        title="Connect a WooCommerce store first"
        description="Products from a category are uploaded to a connected WooCommerce store."
        action={
          <Button asChild>
            <Link href="/settings/integrations">Open Integrations</Link>
          </Button>
        }
      />
    );
  }

  const syncOn = store.pricingSyncEnabled || store.inventorySyncEnabled;
  const items = listing.data?.items ?? [];
  const atLimit = selected.size >= CATEGORY_IMPORT_PAGE_SIZE;

  return (
    <div className="space-y-6" data-testid="category-import">
      <Alert variant={syncOn ? "warning" : "default"} data-testid="category-import-sync-notice">
        <AlertTitle>Uploaded as WooCommerce drafts. Nothing else is done.</AlertTitle>
        <AlertDescription>
          <p>
            Each product is imported with your pricing rules and stock setting, then created in{" "}
            {store.name} as a draft for you to review in WordPress. No AI rewriting, no orders.
          </p>
          <p className="mt-2">
            {syncOn
              ? "This store's price and stock updates are on, so DropPilot will keep changing these products after the upload. "
              : "This store's price and stock updates are off, so DropPilot will not change these products after the upload. "}
            <Link
              className="underline"
              href={`/settings/integrations#woocommerce-sync-${store.id}`}
              data-testid="category-import-sync-link"
            >
              {syncOn ? "Turn them off for this store" : "Change this for the store"}
            </Link>
            .
          </p>
        </AlertDescription>
      </Alert>

      <div className="grid gap-4 md:grid-cols-3">
        {connected.length > 1 ? (
          <div className="space-y-2">
            <Label htmlFor="category-import-store">Store</Label>
            <select
              id="category-import-store"
              className={SELECT_CLASS}
              value={store.id}
              onChange={(event) => {
                setChosenStoreId(event.target.value);
                resetListing();
              }}
            >
              {connected.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                </option>
              ))}
            </select>
          </div>
        ) : null}

        {useFeed ? (
          <div className="space-y-2">
            <Label htmlFor="category-import-feed">Supplier feed</Label>
            <select
              id="category-import-feed"
              className={SELECT_CLASS}
              value={feedName ?? ""}
              onChange={(event) => {
                setFeedName(event.target.value || null);
                resetListing();
              }}
              data-testid="category-import-feed"
            >
              <option value="">Select a feed…</option>
              {(feeds.data ?? []).map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          </div>
        ) : (
          <>
            <div className="space-y-2">
              <Label htmlFor="category-import-parent">Category</Label>
              <select
                id="category-import-parent"
                className={SELECT_CLASS}
                value={parentId ?? ""}
                disabled={categories.isLoading}
                onChange={(event) => {
                  setParentId(event.target.value ? Number(event.target.value) : null);
                  setChildId(null);
                  resetListing();
                }}
                data-testid="category-import-parent"
              >
                <option value="">
                  {categories.isLoading ? "Loading categories…" : "Select a category…"}
                </option>
                {parents.map((category) => (
                  <option key={category.id} value={category.id}>
                    {category.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="space-y-2">
              <Label htmlFor="category-import-child">Subcategory</Label>
              <select
                id="category-import-child"
                className={SELECT_CLASS}
                value={childId ?? ""}
                disabled={parentId === null || children.length === 0}
                onChange={(event) => {
                  setChildId(event.target.value ? Number(event.target.value) : null);
                  resetListing();
                }}
                data-testid="category-import-child"
              >
                <option value="">All of this category</option>
                {children.map((category) => (
                  <option key={category.id} value={category.id}>
                    {category.name}
                  </option>
                ))}
              </select>
            </div>
          </>
        )}
      </div>

      <p className="text-sm text-muted-foreground">
        <button
          type="button"
          className="underline"
          onClick={() => {
            setUseFeed((current) => !current);
            resetListing();
          }}
          data-testid="category-import-toggle-source"
        >
          {useFeed ? "Browse by category instead" : "Browse a supplier feed instead"}
        </button>
      </p>

      {categories.isError && !useFeed ? (
        <Alert variant="destructive" data-testid="category-import-categories-error">
          <AlertTitle>AliExpress categories could not be loaded</AlertTitle>
          <AlertDescription>
            {categories.error instanceof ApiError
              ? categories.error.message
              : "Try again in a moment."}
          </AlertDescription>
        </Alert>
      ) : null}

      {searchUnavailable ? (
        <Alert variant="warning" data-testid="category-import-search-unavailable">
          <AlertTitle>AliExpress did not list this category</AlertTitle>
          <AlertDescription>
            <p>{listing.error?.message}</p>
            <Button
              className="mt-3"
              variant="outline"
              size="sm"
              onClick={() => {
                setUseFeed(true);
                resetListing();
              }}
            >
              Choose a supplier feed
            </Button>
          </AlertDescription>
        </Alert>
      ) : listing.isError ? (
        <ErrorState
          title="The products could not be loaded"
          description={
            listing.error instanceof ApiError ? listing.error.message : "Try again in a moment."
          }
          requestId={listing.error instanceof ApiError ? listing.error.requestId : null}
          onRetry={() => void listing.refetch()}
        />
      ) : null}

      {source && listing.isLoading ? <Skeleton className="h-64 w-full" /> : null}

      {source && listing.data && items.length === 0 ? (
        <EmptyState
          icon={PackageSearch}
          title="No products here"
          description={
            useFeed
              ? "AliExpress returned nothing for this feed."
              : "AliExpress returned nothing for this category. Try a subcategory or another category."
          }
        />
      ) : null}

      {source && listing.data && items.length > 0 ? (
        <div className="space-y-4">
          <ul className="divide-y rounded-md border" data-testid="category-import-products">
            {items.map((product) => {
              const checked = selected.has(product.externalId);
              const disabled =
                product.alreadyUploaded || running || (!checked && atLimit) || !canUpload;
              return (
                <li
                  key={product.externalId}
                  className="flex items-center gap-4 p-3"
                  data-testid={`category-import-product-${product.externalId}`}
                >
                  <input
                    type="checkbox"
                    className="h-5 w-5"
                    aria-label={`Select ${product.title ?? product.externalId}`}
                    checked={checked}
                    disabled={disabled}
                    onChange={() => toggle(product)}
                  />
                  {product.imageUrl ? (
                    // Supplier CDN image: remote, unknown size, allowed by the CSP.
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={product.imageUrl}
                      alt=""
                      loading="lazy"
                      className="h-16 w-16 rounded object-cover"
                    />
                  ) : (
                    <div className="h-16 w-16 rounded bg-muted" aria-hidden />
                  )}
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium">
                      {product.title ?? product.externalId}
                    </p>
                    <p className="mt-1 text-sm text-muted-foreground">
                      {formatPrice(product)}
                      {product.orders !== null ? ` · ${product.orders} orders` : ""}
                      {product.rating !== null ? ` · ${product.rating} ★` : ""}
                    </p>
                  </div>
                  {product.alreadyUploaded ? (
                    <Badge variant="outline">Already uploaded</Badge>
                  ) : null}
                </li>
              );
            })}
          </ul>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-sm text-muted-foreground" data-testid="category-import-count">
              {selected.size} of {CATEGORY_IMPORT_PAGE_SIZE} selected · page {listing.data.page}
            </p>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                disabled={page <= 1 || listing.isFetching}
                onClick={() => setPage((current) => Math.max(1, current - 1))}
              >
                Previous 25
              </Button>
              <Button
                variant="outline"
                disabled={!listing.data.hasNext || listing.isFetching}
                onClick={() => setPage((current) => current + 1)}
                data-testid="category-import-next"
              >
                Next 25
              </Button>
              <Button
                disabled={!canUpload || selected.size === 0 || start.isPending || running}
                onClick={upload}
                data-testid="category-import-upload"
              >
                {start.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}
                Upload to WooCommerce
              </Button>
            </div>
          </div>
          {!canUpload ? (
            <p className="text-sm text-muted-foreground">
              Only an owner or admin can upload products.
            </p>
          ) : null}
        </div>
      ) : null}

      {start.isError ? (
        <Alert variant="destructive" data-testid="category-import-start-error">
          <AlertTitle>The upload could not be started</AlertTitle>
          <AlertDescription>
            {start.error instanceof ApiError ? start.error.message : "Try again in a moment."}
          </AlertDescription>
        </Alert>
      ) : null}

      {batch.data ? (
        <section className="rounded-md border p-4" data-testid="category-import-progress">
          <h2 className="text-base font-semibold">
            {batch.data.finished ? "Upload finished" : "Uploading…"}
          </h2>
          <p className="mt-1 text-sm text-muted-foreground" data-testid="category-import-progress-count">
            {batch.data.completed} of {batch.data.total} done
          </p>
          <ul className="mt-3">
            {batch.data.items.map((item) => (
              <ProgressRow key={item.externalId} item={item} />
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}

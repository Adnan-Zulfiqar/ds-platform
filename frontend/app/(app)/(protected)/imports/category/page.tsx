import type { Metadata } from "next";

import { CategoryImport } from "@/components/imports/category-import";
import { PageHeader } from "@/components/ui/page-header";

export const metadata: Metadata = { title: "Import from a category" };

/**
 * Category to WooCommerce: browse an AliExpress category 25 at a time and
 * upload the ticked products to a WooCommerce store as drafts.
 */
export default function CategoryImportPage() {
  return (
    <div className="space-y-6">
      <PageHeader
        title="Import from a category"
        description="Pick an AliExpress category, tick up to 25 products, and upload them to your WooCommerce store as drafts."
      />
      <CategoryImport />
    </div>
  );
}

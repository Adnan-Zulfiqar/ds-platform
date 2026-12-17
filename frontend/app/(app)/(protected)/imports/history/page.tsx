import type { Metadata } from "next";
import Link from "next/link";

import { ImportHistoryTable } from "@/components/products/import-history-table";
import { Button } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/page-header";

export const metadata: Metadata = { title: "Import History" };

/**
 * Supplier import attempts — successes, failures, and in-progress jobs.
 */
export default function ImportHistoryPage() {
  return (
    <div className="space-y-6">
      <PageHeader
        title="Import History"
        description="Every Import as Draft attempt for this workspace, including failures."
        actions={
          <Button asChild variant="outline">
            <Link href="/imports/category">Import from a category</Link>
          </Button>
        }
      />
      <ImportHistoryTable />
    </div>
  );
}

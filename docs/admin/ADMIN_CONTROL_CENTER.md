# Admin Control Center (D-018, D-019)

Status: **all 10 phases built.** The platform console
from Track E5 ([E5 doc](../track-e/E5_PLATFORM_ADMIN.md)) grows into a full
operator console, one tested pull request per phase.

## Owner decisions

| Date | Decision |
|---|---|
| 2026-10-08 (D-018) | Roles, sessions, re-authentication, richer audit. Impersonation stays out. |
| 2026-10-09 (D-019) | **Operators may view and manage complete workspace data**: users, stores, products, drafts, listings, orders, inventory, jobs, billing, integrations, notifications and audit records. This supersedes D-018's "read-only". Secrets stay hidden. Sensitive actions need re-authentication, a reason and an immutable audit row. No arbitrary code execution. No deletion of customer data without a protected workflow. A support session only if it is safe. |

**How operators reach workspace data.** An operator request names one
workspace. `platform_workspace` then:

- checks the permission;
- audits the visit as `workspace_viewed`, recording the route;
- sets the tenant context to that workspace.

Everything after that runs through the merchant's own tenant-scoped
repositories. No unscoped query is added for workspace data, and one
request cannot span two workspaces. Cross-workspace numbers come only from
`PlatformMetrics`, which returns counts and never rows.

## Phases

| Phase | Scope | State |
|---|---|---|
| 1 | Operator roles and permission matrix, sessions with revoke, re-authentication, richer audit | Merged (#95) |
| 2 | Live dashboard; workspace entry (D-019); routed console with sidebar | Merged (#96) |
| 3 | Workspace drill-down: users, stores, products, drafts, listings, orders, inventory, notifications; filters, pagination, CSV export | Merged (#97) |
| 4 | User controls and support sessions | Merged (#98) |
| 5 | Stores and integrations: pause/resume (enforced), syncs, webhooks | Merged (#99) |
| 6 | Catalogue and order actions | Merged (#100) |
| 7 | Jobs: failed and stuck detection, retry, cancel | Merged (#101) |
| 8 | Billing: trial extension, plan override, feature flags | Merged (#102) |
| 9 | Audit and security centre; immutable audit at the database | Merged (#103) |
| 10 | System settings: maintenance mode, announcements, broadcasts | Built (this PR) |

## Phase 1 as built

### Roles and permissions

The matrix lives in code (`app/core/platform_permissions.py`), not in the
database. Changing who may do what is a security change and goes through
review. An operator's `role` column only names a row of the matrix; an
unknown role grants nothing.

| Permission | Super admin | Admin | Support | Finance | Operations | Auditor |
|---|:-:|:-:|:-:|:-:|:-:|:-:|
| `dashboard.read`: platform-wide metrics and health | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `tenants.read`: workspace list | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| `tenants.suspend`: suspend or reactivate a workspace | ✓ | ✓ | | | ✓ | |
| `workspace.data.read`: everything inside one workspace | ✓ | ✓ | ✓ | | ✓ | ✓ |
| `support.session`: open a support session (needed for workspace changes) | ✓ | ✓ | ✓ | | ✓ | |
| `users.manage` | ✓ | ✓ | ✓ | | | |
| `stores.manage` | ✓ | ✓ | | | ✓ | |
| `catalog.manage` | ✓ | ✓ | | | ✓ | |
| `orders.manage` | ✓ | ✓ | | | ✓ | |
| `jobs.read` | ✓ | ✓ | ✓ | | ✓ | ✓ |
| `jobs.manage` | ✓ | ✓ | | | ✓ | |
| `billing.read` | ✓ | ✓ | | ✓ | | ✓ |
| `billing.manage` | ✓ | ✓ | | ✓ | | |
| `operators.read`: operator list and their sessions | ✓ | ✓ | | | | ✓ |
| `operators.manage`: role change, deactivate, end sessions | ✓ | | | | | |
| `audit.read` | ✓ | ✓ | | | | ✓ |
| `audit.export` | ✓ | ✓ | | | | ✓ |
| `settings.manage`: maintenance mode, announcements, broadcasts | ✓ | | | | | |

The matrix is code (`app/core/platform_permissions.py`); unit tests pin
the rules that matter:
- only the super admin manages operators and settings;
- the auditor holds only read permissions;
- every role that can change a workspace can also open a support session
  and read workspace data.

- **Server-side enforcement.** Each route declares its permission as a
  dependency (`require_platform_permission`). The console hides what a role
  cannot do, but only for convenience.
- **Refusals are audited.** A refusal returns 403 and writes a
  `permission_denied` audit row with outcome `failure`, in its own
  transaction.

### Sessions

- **One session per sign-in.** Every sign-in opens a row in
  `platform_admin_sessions`, and the token carries its id (`sid`).
- **Checked on every request.** The session must exist, belong to the
  operator, be unrevoked and unexpired, and the operator must be active.
  Revoking a session ends access at once, not at token expiry.
- **Old tokens refused.** Tokens issued before this change have no `sid`
  and are refused, so every operator signs in again once.
- **What ends a session:**
  - **Sign-out** revokes it on the server.
  - **The operator**, for their own other sessions.
  - **A super admin**, for all of another operator's sessions.
  - **A role change or a deactivation** revokes all of the target's
    sessions immediately.
- **Last seen** is recorded at most once a minute per session.

### Re-authentication

- **Which actions.** Changing access needs the password and a **new** TOTP
  code, entered in this session within the last 10 minutes:
  - suspending or reactivating a workspace;
  - every operator-management action.
- **Refusal.** Without it the server answers 403 `reauth_required`. The
  console then asks for both and retries the action once.
- **Replay.** The code is consumed like a sign-in code, so it cannot be
  replayed.
- **Rate limit.** Re-authentication has its own limit: 10 per 15 minutes
  per address.

### Protections on operator management

- **Nobody changes their own access.** No operator can change their own
  role or deactivate themselves; another operator must do it.
- **One super admin always remains.** The last active super admin cannot
  be demoted or deactivated. Every privilege change locks the active super
  admin rows first, so two super admins demoting each other at the same
  moment cannot both succeed.
- **Creating accounts stays on the server.**
  `scripts/create_platform_admin.py` now takes `--role`, which defaults to
  `super_admin`. There is still no web path that creates an operator.

### Audit

Each `platform_admin_audit` row now also records:

- the user agent and the request id (which matches the server log line);
- the actor's role at that moment;
- the outcome (`success` or `failure`);
- a generic target (`workspace`, `operator` or `session`, plus its id).

Existing rows stay valid (migration `0052`).

### Admin control inventory (phase 1)

| Control | Route | Permission | Re-auth | Audited as |
|---|---|---|:-:|---|
| Sign in | `POST /platform/auth/login` | — | | `login_succeeded` / `login_failed` |
| Sign out | `POST /platform/auth/logout` | signed in | | `logout` |
| Re-authenticate | `POST /platform/auth/reauth` | signed in | | `reauth_succeeded` / `reauth_failed` |
| My sessions | `GET /platform/auth/sessions` | signed in | | — |
| End one of my sessions | `POST /platform/auth/sessions/{id}/revoke` | signed in | | `session_revoked` |
| Operator list | `GET /platform/operators` | `operators.read` | | — |
| An operator's sessions | `GET /platform/operators/{id}/sessions` | `operators.read` | | — |
| Change role | `POST /platform/operators/{id}/role` | `operators.manage` | ✓ | `operator_role_changed` |
| Deactivate / reactivate | `POST /platform/operators/{id}/deactivate`, `…/reactivate` | `operators.manage` | ✓ | `operator_deactivated` / `operator_reactivated` |
| End all their sessions | `POST /platform/operators/{id}/sessions/revoke` | `operators.manage` | ✓ | `operator_sessions_revoked` |
| Workspace list | `GET /platform/tenants` | `tenants.read` | | — |
| Workspace health | `GET /platform/tenants/{id}/health` | `tenants.read` | | — |
| Suspend / reactivate workspace | `POST /platform/tenants/{id}/suspend`, `…/reactivate` | `tenants.suspend` | ✓ | `tenant_suspended` / `tenant_reactivated` |
| Audit log | `GET /platform/audit` | `audit.read` | | — |
| Any refusal for a missing permission | — | — | | `permission_denied` (failure) |

Reads are not audited in phase 1. Phase 3 audits every view into a
workspace, as decided.

## Phase 2 as built

- **Dashboard** (`GET /platform/dashboard`, `dashboard.read`). It gives
  live counts from the database:
  - workspaces by status and new this week or month;
  - active and new users;
  - stores by status and platform;
  - products, and listings by status;
  - orders imported in the last day and week;
  - subscriptions by plan and status, and trials ending this week;
  - failures in the last 24 hours, by kind;
  - stuck jobs:
    - order and inventory syncs `running` for over 30 minutes, which
      block that workspace's next sync;
    - AI pipeline runs with no heartbeat for 20 minutes;
  - open operator sessions, and refused operator actions in 24 hours;
  - workspace signups per day for 30 days, and orders per day for 14 days,
    with every day present, zeros included;
  - system: database (on the request's own connection), Redis, and the
    schema revision.

  The console refreshes it every minute.
- **Workspace entry** (`GET /platform/workspaces/{id}`,
  `workspace.data.read`). It shows users, stores, products, orders and
  listings by status, the subscription summary and 24-hour health, all read
  through tenant-scoped repositories. The Stripe customer id is reduced to
  "has one: yes/no". Every visit writes `workspace_viewed`.
- **Console.** It is now a routed app with a sidebar filtered by
  permission: Dashboard, Workspaces, workspace page with tabs, Operators,
  Audit log, My sessions. Suspend and reactivate moved onto the workspace
  page.
- **Redis probe.** `check_redis_health` now also reports a client error that
  is not a `RedisError` as "down" instead of raising.

### Verified (phase 2)

`test_platform_console_dashboard.py` covers:

- the dashboard counts two newly registered workspaces and their users;
- the dashboard reports database and schema;
- 31 and 14 daily points;
- every role reads the dashboard;
- the overview counts only its own workspace, carries no secret field, and
  is audited with its route;
- Finance gets 403 inside a workspace;
- an unknown workspace is 404 and not audited as a view.

Playwright covers the dashboard numbers, opening a workspace, suspension
with re-authentication, and Finance's restricted navigation.

## Security review (after phase 10)

An independent read-only review of the whole operator diff found:

- no missing authorization dependency;
- no cross-workspace read path;
- no secret in any response schema;
- no problem with the immutable-audit trigger or migrations 0053–0057.

Its findings, and what was done:

| # | Finding | Fix |
|---|---|---|
| 1 (high) | **WooCommerce order webhooks were not exempt from maintenance mode.** Orders placed during maintenance were refused; WooCommerce disables a webhook after repeated failures. | `/woocommerce/webhooks/` is exempt, and the unit test covers it. |
| 2 | **The last-owner check was not locked.** Two concurrent disables could leave no active owner. | The owner rows are locked (`FOR UPDATE`, in id order) before counting. |
| 3 | **Turning maintenance on or off filled the in-process cache before commit.** | The change is no longer cached; the next read after commit fills the cache. |
| 4 | **Timezone-naive announcement dates gave a 500.** | `AwareDatetime`: a naive date is a 422. |
| 5 | **Broadcasts:** one workspace failing stopped the rest, and a dismissed (soft-deleted) copy counted as unsent. | Each workspace is isolated (`try`/log/continue), and the idempotency check includes deleted copies. |
| 6 | **Clearing a feature override physically deletes the row.** | Kept, and recorded as an exception to CLAUDE.md §5's soft-delete rule. An override is operator configuration, not customer data; its whole history is in the audit trail (before/after). |
| 7 | **Several workspace changes left no trace when they failed.** | Every workspace change now writes an `outcome=failure` audit row, in its own transaction, with the reason and the error. |
| 8 | **Registration and invitation acceptance still work during maintenance**, because the auth router is outside the guard. | Documented as intended: maintenance pauses changes to existing workspaces, not sign-up. |
| 9 | **A negative number in a CSV export was prefixed with `'` as if it were a formula.** | Plain numbers keep their sign; only text is prefixed. |

## Phase 10 as built

### Migration `0057`

- `platform_settings` (one row per key, JSON value).
- `platform_announcements` (title, body, level, start and end).

Both sit above every tenant (`PlatformSettingsRepository`, on the
CLAUDE.md §4 list).

### Maintenance mode

While it is on, **the merchant API is read-only**: every non-GET request
to a tenant router answers 503 `maintenance`.

- **Sign-in still works**, and so does the operator console.
- **Inbound provider traffic** (Stripe, AliExpress and Shopify webhooks,
  eBay account deletion, OAuth callbacks, the Shopify install claim) is
  exempt, because a refused webhook can be a lost order or a missed
  compliance request. A unit test pins the exempt and non-exempt paths.
- **Background jobs keep running.** Maintenance means "no new changes from
  the app", not a full stop.
- **How it is enforced.** A dependency (`MaintenanceGuard`) on every tenant
  router reads the flag through the request's own session, cached
  in-process for 5 seconds, so a change reaches every worker within 5
  seconds. The test suite clears that cache around every test.

### Announcements and broadcasts

- **Announcements** are banners across the merchant app. They have a
  level (info, warning or critical), start now, and end optionally or by
  "End now".
  - The merchant app reads them, and the maintenance state, from the
    public `GET /api/v1/system/status`, which carries no tenant data.
  - The banner is silent when there is nothing to show, or when the status
    cannot be read.
- **Broadcasts** put one notification in every active workspace through the
  Celery task `notifications.broadcast`.
  - The task is queued **after the request commits** its audit row.
  - Each workspace commits on its own.
  - It is idempotent: a re-run finds the first copy by its broadcast id.

### Routes (writes need `settings.manage`, i.e. super admin, and re-authentication)

| Route | Audited as |
|---|---|
| `GET /platform/settings` (`dashboard.read`) | — |
| `POST /platform/settings/maintenance {enabled, message}` | `maintenance_enabled` / `maintenance_disabled` |
| `POST /platform/announcements {title, body, level, startsAt?, endsAt?}` | `announcement_created` |
| `POST /platform/announcements/{id}/end` | `announcement_ended` |
| `POST /platform/broadcasts {title, body}` → 202 | `broadcast_sent` (with its id) |

### Verified (phase 10)

- `test_platform_settings.py` covers:
  - with maintenance on, a merchant write is 503 `maintenance`, while reads
    and sign-in work and the public status shows the message; off restores
    writes; both changes are audited;
  - an Admin is refused all three settings writes but can read;
  - an announcement is public while live and gone once ended;
  - a broadcast is audited with its id, and its task creates exactly one
    copy per active workspace even when run twice.
- `test_maintenance_exemptions.py`: provider traffic is exempt, merchant
  changes are not.
- Playwright (`platform-settings.spec.ts`):
  - starting maintenance through re-authentication sends the message;
  - the merchant shell shows the maintenance and announcement banners.
- The shared e2e fixtures (`ai-studio`, `catalogue`, `channels`, `home`,
  `shell`) answer `/system/status` with nothing to show, so existing specs
  that fail on unmocked calls or console errors are unaffected.

## Phase 9 as built

### The audit trail cannot be changed (migration `0056`)

- **The trigger.** A trigger on `platform_admin_audit` refuses `UPDATE`,
  `DELETE` and `TRUNCATE` with "append-only". This holds for any code
  path and any statement run through the application's database role.
- **The one allowed change.** The foreign keys `admin_id` and
  `target_tenant_id` are `ON DELETE SET NULL`, so the trigger accepts an
  update in which every other column is unchanged and those two stay the
  same or become NULL.
- **Known limitation.** A database superuser can disable a trigger. Making
  the trail tamper-evident against the database owner would need hash
  chaining or an external write-once store, which is out of this phase's
  scope.

### Centre (`audit.read`; export needs `audit.export` and re-authentication)

| Route | What |
|---|---|
| `GET /platform/audit/search?action&outcome&adminId&tenantId&since&until&page&size` | Filtered, paged trail with the operator's email. `action` ending in `_` is a literal prefix (e.g. `workspace_`). |
| `GET /platform/security?hours=` | Refusals by kind (`login_failed`, `reauth_failed`, `permission_denied`, failed workspace actions) and the 10 addresses with the most |
| `GET /platform/audit/export?…same filters` | CSV, at most 10 000 rows, formula-safe, `no-store`. The export is itself audited as `audit_exported`, with its row count and filters. |

The earlier `GET /platform/audit?limit` stays for compatibility.

The console's Audit log page has the security summary (24 hours, 7 or 30
days), filters, paging, a detail panel per row with the full `detail`,
user agent and request id, and the export.

### Verified (phase 9)

`test_platform_audit_centre.py` covers:

- **In the database:** `UPDATE`, `DELETE` and `TRUNCATE` on an audit row
  are refused and the row is unchanged.
- **The allowed change:** deleting an operator still clears their
  `admin_id` on audit rows.
- **Search:**
  - a prefix finds 4 of 5 rows and pages them 2 at a time;
  - outcome and exact action filter correctly;
  - an unknown workspace returns nothing;
  - the operator's email is joined in.
- **Security summary:** two failed sign-ins are counted, with their
  address.
- **Export:** refused without re-authentication; after it, a CSV of the
  filtered rows, itself audited with rows 1 and the filter.
- **Roles:** Support cannot search, export or see security.

Playwright (`platform-audit.spec.ts`) covers the security summary, filters
reaching the search as parameters, the row detail, and an export through
re-authentication.

## Phase 8 as built

### Migration `0055`

- **`tenant_subscriptions`** gains `plan_override`, `plan_override_ai`,
  `plan_override_until` and `plan_override_reason`.
- **`feature_flags`** holds platform reference data, seeded **on**.
- **`tenant_feature_flags`** holds one workspace's overrides.

### Billing actions (`billing.manage`, re-authentication, reason; **no support session**)

Billing is account-level, not the workspace's data. Finance handles it
without being able to operate inside a workspace (Finance has neither
`workspace.data.read` nor `support.session`). This is the one deliberate
exception to "every workspace change needs a support session".

| Action | Route | Effect | Audited as |
|---|---|---|---|
| View | `GET …/billing` (`billing.read`) | Entitlement as the merchant's own billing page computes it, the override, the switches, and whether Stripe enforcement is on | `workspace_viewed` |
| Extend the trial | `POST …/billing/trial {days 1–90}` | From today or the current end, whichever is later; the workspace is notified | `workspace_trial_extended` (before/after) |
| Plan override | `POST …/billing/plan-override {plan, ai, days 1–365}` or `{plan, ai, permanent: true}` (exactly one of the two) | `plan` is starter, growth, pro, or **unlimited** (internal, 1,000,000 listings: never sold, not in the plan list, refused by checkout; owner decision 2026-12-18, since a listing counts per variant and Pro ran out at 146 of the owner's products). While it lasts, `BillingService.entitlement()` uses it **whatever Stripe says**; a timed override ends on its own, a permanent one (stored as end date 9999-12-31, owner request 2026-12-18, for the operator's own and other complimentary workspaces) lasts until removed; the workspace is notified | `workspace_plan_override_set` (before/after, `after.permanent`) |
| Remove override | `POST …/billing/plan-override/clear` | Stripe decides again | `workspace_plan_override_cleared` |
| Feature switch | `POST …/feature-flags/{key} {enabled: true\|false\|null}` | `null` removes the override | `workspace_feature_flag_set` (before/after) |
| Platform default | `POST /platform/feature-flags/{key}` (`settings.manage`: super admin only) | Applies to every workspace without an override | `feature_flag_default_set` |

The plan override changes what limits apply. Limits are enforced only where
billing is (`BillingGate`, i.e. when Stripe is configured), and the console
says when it is not.

### Feature switches, each with a real reader

| Key | Where it is enforced |
|---|---|
| `ai_bulk_pipeline` | `PipelineBulkRunService.create`, which refuses with `feature_disabled` (403) |
| `supplier_auto_ordering` | the `supplier_orders.auto_place` task, which places nothing |
| `channel_publishing` | `PublishReadinessService`, which adds the blocker `publishing_disabled`, so no channel publishes |

`tests/unit/test_feature_flags_are_wired.py` fails if a known switch is not
seeded by the migration or has no reader outside the flag service.

### Verified (phase 8)

- `test_platform_billing.py` covers:
  - Finance extends a trial by exactly 10 days without a support session,
    audited with before/after, and the workspace is notified;
  - a Pro override makes the **merchant's own** `GET /billing` report Pro,
    and clearing it reverts;
  - switching `ai_bulk_pipeline` off makes the pipeline service refuse,
    and clearing the override restores the default;
  - an Admin cannot change a platform default but a super admin can, and
    it then applies to a workspace without an override;
  - billing changes need re-authentication;
  - Support cannot see billing.
- `test_supplier_auto_and_tracking.py`: auto mode places nothing while
  `supplier_auto_ordering` is off for the workspace.
- `test_woocommerce_price_quantity.py`: publishing is refused with
  `publishing_disabled`.
- Playwright (`platform-billing.spec.ts`): extend a trial through
  re-authentication, and switch a feature off with a two-click confirm.

## Phase 7 as built

### Where job state comes from

Celery keeps no job table; a permanently failed task is a log line
(`task_failed_permanently`). The jobs page reads the run tables the
application already writes, and says so on the page.

| Kind | Table | Failed (last 7 days) | Stuck (now) |
|---|---|---|---|
| Order sync | `order_sync_runs` | `failed` | `running` for 30+ min |
| Inventory sync | `inventory_sync_runs` | `failed` | `running` for 30+ min |
| Product import | `product_imports` | `failed` | `running` for 30+ min |
| AI pipeline run | `pipeline_bulk_runs` | `failed`, `partial` | `running`, no heartbeat for 20 min |
| Pricing rule run | `rule_applications` | `failed`, `partial` | `running`, no heartbeat for 15 min |
| Supplier order | `supplier_orders` | `failed` | `placing` or `queued` unchanged for 10 min |
| Automation run | `automation_runs` | `failed` | `running` for 30+ min |

The thresholds match the application's own stale sweeps where one exists.

### Cross-workspace reads (`jobs.read`)

- `GET /platform/jobs/summary`: failed and stuck counts per kind.
- `GET /platform/jobs?kind&state&tenantId&page&size`: rows with workspace,
  status, timings and the job's own error text.

Both come from `PlatformJobsMonitor`, the one new unscoped class in this
phase. It is on the CLAUDE.md §4 list under D-019 and returns job fields
only.

### Actions (`jobs.manage`, in the job's workspace: support session and re-authentication)

| Action | Route | Rule | Audited as |
|---|---|---|---|
| Close a stuck sync | `POST /platform/workspaces/{tid}/jobs/{order_sync\|inventory_sync}/{id}/close` | Only `running` for 30+ minutes; marked `failed` with `closed_by_support`. This clears the conflict that otherwise blocks every later sync of the workspace. | `workspace_sync_run_closed` |
| Cancel an AI pipeline run | `…/jobs/pipeline_run/{id}/cancel` | `PipelineBulkRunService.cancel` (never waits on a worker's lock) | `workspace_pipeline_run_cancelled` |
| Cancel a pricing rule run | `…/jobs/rule_application/{id}/cancel` | `RuleApplicationService.cancel` (cooperative; written batches keep their prices) | `workspace_rule_application_cancelled` |
| Run an automation again | `…/jobs/automation_run/{id}/retry` | `AutomationService.run_rule` | `workspace_automation_retried` |

- **Retrying the other kinds.** A failed sync is retried with "sync now"
  (phase 5) and a failed import with "Retry" (phase 6); the jobs page links
  to the workspace.
- **Supplier orders** are released from the order (phase 6), never
  replayed: a replay could buy the goods twice.

### Verified (phase 7)

`test_platform_jobs.py` covers:

- failed runs from two workspaces are listed with their workspace and error,
  with exactly the job fields, filterable by workspace, and counted in the
  summary;
- a 2-hour-old `running` sync is listed as stuck and a 2-minute-old one is
  not;
- closing the stuck one marks it `closed_by_support` and is audited, while
  closing the live one is a 409;
- Finance cannot read jobs;
- Support can read jobs but not close them;
- unknown jobs are 404.

Playwright (`platform-jobs.spec.ts`) covers the summary, the stuck list,
and closing a stuck run through re-authentication with the typed reason.

## Phase 6 as built

All actions need a support session and re-authentication. Each reuses the
merchant's own service, with its guards.

| Action | Route | Permission | Reuses / guard | Audited as |
|---|---|---|---|---|
| Import attempts (view) | `GET …/imports?status=` | `workspace.data.read` | tenant-scoped list | `workspace_viewed` |
| Retry a failed import | `POST …/imports/{iid}/retry` | `catalog.manage` | `ProductImportService.retry_import` (only `failed`) | `workspace_import_retried` |
| Push price and stock again | `POST …/products/{pid}/resync-listings` | `catalog.manage` | the merchant's after-commit channel push; paused stores are skipped | `workspace_listings_resync_queued` (with listing count) |
| Refresh an order | `POST …/orders/{oid}/refresh` | `orders.manage` | `OrderSyncService.refresh_order` | `workspace_order_refreshed` |
| Release a stuck supplier order | `POST …/orders/{oid}/supplier-order/release` | `orders.manage` | `SupplierOrderingService.release` (only from `placing`, D-017) | `workspace_supplier_order_released` |

- **Releasing a stuck supplier order** is recorded on the row as
  `released_by_support`, not as the merchant's own release.
- **The console warns**, and asks for a second click, before a release:
  if AliExpress did create the order, releasing it lets it be bought
  twice.
- **Failed attempts** (no supplier connection, a non-failed import) are
  audited as `failure` in their own transaction, as in phase 5.

### Verified (phase 6)

`test_platform_workspace_catalog.py` covers:

- failed imports are listed by status, and a retry that cannot run is
  audited as a failure;
- a re-push is queued and audited with its listing count;
- a stuck supplier order is released as support, and a second release is a
  409;
- an order refresh without a supplier connection is audited as a failure;
- Support gets `permission_denied`;
- another workspace's order is a 404 and untouched.

Playwright (`platform-workspace-catalog.spec.ts`) covers the release with
a two-click confirm and the exact reason.

## Phase 5 as built

### An operator pause on a store (migration `0054`)

`stores.sync_paused_at` and `sync_paused_reason`. While they are set,
**DropPilot stops writing to that store**:

- **Price and stock pushes.** The listing is skipped silently, not marked
  as an error the merchant must fix, for:
  - Shopify (`shopify.push_price_quantity`);
  - eBay (`EbayPriceQuantitySync.push`);
  - WooCommerce (`WooCommercePriceQuantitySync.push`).

  This covers automatic and merchant-triggered pushes alike.
- **New publishes** to any channel are refused by the shared
  `PublishReadinessService` with the blocker `store_paused` and a message
  saying support paused it.
- **Orders keep flowing in.** Imports and webhooks still record them, so
  nothing is lost while a store is paused.

The merchant gets a notification on pause and on resume.

**Decision recorded:** the earlier per-store switches
(`order_sync_enabled`, `inventory_sync_enabled`, `pricing_sync_enabled`)
are written by the merchant's settings but are **not enforced anywhere**.
That was found during this phase and is left unchanged.

- **Why not enforce them here.** Their exact semantics are a merchant
  product decision, and each channel combines price and stock differently.
- **What the operator gets instead.** One explicit pause, enforced at every
  write.

The unenforced switches are a known limitation.

### Actions (`stores.manage`, support session, re-authentication)

| Action | Route | Reuses | Audited as |
|---|---|---|---|
| Pause / resume | `POST …/stores/{sid}/pause`, `…/resume` | — | `workspace_store_paused` / `workspace_store_resumed` |
| Supplier order sync now | `POST …/sync/orders` | `OrderSyncService.sync_orders` (a running sync is a 409) | `workspace_order_sync_started` |
| Inventory sync now | `POST …/sync/inventory {storeId?}` | `InventorySyncService.sync`, then the same after-commit channel push as the merchant's button | `workspace_inventory_sync_started` |
| Re-register Shopify webhooks | `POST …/stores/{sid}/shopify/webhooks` | `ShopifyService.register_webhooks` (creates only what is missing) | `workspace_shopify_webhooks_reconciled` |

- **Failed actions are audited too.** A sync or registration that fails
  rolls the request back, so its attempt is written as `outcome=failure`
  in its own transaction, with the error.
- **Disconnecting a store is not offered.** Reconnecting needs the
  merchant's own OAuth consent, so a disconnect by an operator could not be
  undone by an operator. The pause covers the "stop it now" need.

### Verified (phase 5)

- `test_platform_workspace_stores.py` covers:
  - pause and resume are visible on the list and in workspace
    notifications, and audited with the reason;
  - Support is refused (`permission_denied`);
  - another workspace's store is a 404;
  - a sync that cannot start leaves a `failure` audit row.
- `test_woocommerce_price_quantity.py`, against the in-memory store fake:
  - a paused store receives no PUT and its listing status is untouched;
  - publishing to a paused store is refused with `store_paused`.
- Playwright (`platform-workspace-stores.spec.ts`) covers pause with a
  two-click confirm and the exact reason, the paused badge, and an
  inventory sync.

## Phase 4 as built

### Support sessions: the gate for every workspace change

- **What a change needs.** A change inside a workspace passes
  `platform_workspace(permission, write=True)`, which requires all three
  of:
  1. the permission;
  2. a re-authentication within 10 minutes;
  3. an **open support session for that workspace, held by this operator**.

  Without the session the server answers 403 `support_session_required`,
  and the console says so.
- **Opening one.** `POST /platform/workspaces/{id}/support-session
  {reason, minutes}` needs `support.session` and re-authentication.
  - It lasts 5–120 minutes.
  - It is stored in `platform_support_sessions` (migration `0053`).
  - Opening a new one closes the previous one.
- **Who can see it.** Opening one posts a notification **inside the
  workspace** ("DropPilot support is working in your workspace", with the
  reason), so the merchant sees it. It is audited as
  `support_session_opened`.
- **Ending one.** `POST …/support-session/end`, audited as
  `support_session_ended`. Expiry also ends it, without an action.
- **Why not impersonation.** The operator never acts as the merchant. Each
  change is a named console action, with its own permission, reason and
  audit row. This is the "support session only if it can be implemented
  safely" the owner allowed. No tenant token is ever minted.

### User controls (`users.manage`)

| Action | Route | What it does | Audited as |
|---|---|---|---|
| Disable | `POST …/users/{uid}/disable` | `is_active=false` and every refresh token revoked. **The only active owner cannot be disabled (409)**; suspend the workspace instead. | `workspace_user_disabled` |
| Enable | `POST …/users/{uid}/enable` | `is_active=true` | `workspace_user_enabled` |
| End sessions | `POST …/users/{uid}/end-sessions` | Revokes every refresh token; access tokens end within 15 minutes | `workspace_user_sessions_ended` |
| Require password reset | `POST …/users/{uid}/require-password-reset` | Clears the password hash and ends sessions. Sign-in then fails **exactly like a wrong password**, so no new state leaks. The user sets a new password with "Forgot password", and a linked Google sign-in keeps working | `workspace_user_password_reset_required` |
| Change role | `POST …/users/{uid}/role {role}` | Only `admin`, `member` or `viewer`. **An owner's role is never changed, and nobody is made owner (no ownership transfer).** Their sessions end, so the role applies now | `workspace_user_role_changed`, with before and after |
| Revoke invitation | `POST …/invitations/{iid}/revoke` | Reuses `TeamInvitationService.revoke` | `workspace_invitation_revoked` |

Every action takes a reason (3–500 characters). It is written in the same
transaction as the change, with the target user and the workspace. A user
id from another workspace is a 404, because the tenant-scoped repository
never finds it.

### Verified (phase 4)

`test_platform_workspace_users.py` (11 tests) checks:

- a change is refused first for re-authentication, then for a missing
  support session;
- opening a session is visible in the workspace's notifications and is
  audited;
- ending the session stops further changes;
- a disabled member cannot sign in and an enabled one can;
- the last active owner is protected;
- a role change is audited with before and after, an owner is refused, and
  "owner" is a 422;
- after a required reset the old password fails with the same status and
  message as a wrong one;
- another workspace's user is a 404;
- Finance and Auditor cannot open sessions;
- Operations can open a session but cannot manage users.

Playwright (`platform-workspace-users.spec.ts`) covers:

- the refusal message when no session is open;
- opening a session through re-authentication, with its exact body;
- a two-click destructive disable with its exact reason;
- no role control for an owner.

## Phase 3 as built

Every route is `GET /platform/workspaces/{id}/…`, entered through
`platform_workspace`. Each request checks `workspace.data.read`, is audited
as `workspace_viewed` with its route, and reads through tenant-scoped
repositories.

| View | Route | Filters |
|---|---|---|
| Users | `/users`. Shows roles and live session counts (batched, no N+1). | `active`, search |
| Invitations | `/invitations` | — |
| Stores | `/stores`. Shows sync switches, last sync, last error and health. | `platform`, `status`, search |
| Connections | `/connections`. Covers AliExpress, Shopify (with webhook registration) and eBay. Shows status, expiry and last error, **never a credential**. | — |
| Products and drafts | `/products?publication=published\|draft` | search |
| Product detail | `/products/{id}`: variants, images, listings | — |
| Listings | `/listings` | `status`, `store_id` |
| Orders | `/orders` | `fulfillment_status`, `source`, search |
| Order detail | `/orders/{id}`: buyer and address, items, shipments, history, supplier order | — |
| Sync runs | `/sync-runs?kind=orders\|inventory` | `status` |
| Notifications | `/notifications` | `kind`, search |
| **Export** | `/export/{users\|stores\|products\|drafts\|listings\|orders}` | — |

- **Unknown filter values.** A filter value outside the enum is a 422, not a
  500.
- **Another workspace's id** under this workspace's path is a 404, because
  the tenant predicate never finds it.
- **Exports** need re-authentication.
  - At most 5000 rows each, newest first.
  - They are audited as `workspace_data_exported` with the dataset and the
    row count.
  - Every text cell starting with `= + - @`, a tab or a carriage return is
    prefixed with `'`. Merchant data such as product titles and buyer names
    then cannot run as a spreadsheet formula.
  - Responses carry `Cache-Control: no-store`.
- **Console.** The workspace page gets tabs for Users, Stores, Products,
  Listings, Orders, Sync runs, Notifications and Export.
  - One shared table component provides search, filters, paging, totals,
    and loading, empty and error states.
  - Orders and products open in a side panel.
  - The export reads an error body that arrives as a file, so the re-auth
    prompt works there too.

### Verified (phase 3)

`test_platform_workspace_data.py` (8 tests) covers:

- the users list carries roles and sessions and no password or token hash;
- two workspaces with orders and stores, where each view shows only its own;
- another workspace's order or product id under this workspace's path is a
  404;
- the store's encrypted credentials never appear;
- all 11 list views answer and are audited with their route;
- unknown filter values are a 422;
- an export is refused without re-authentication;
- after re-authentication an export is a CSV whose formula-looking buyer
  name is neutralised, with an audit row recording 1 row;
- Auditor and Support read, Finance is refused.

Playwright (`platform-workspace-data.spec.ts`) covers the users, stores and
connections tabs, an order's detail panel, and an export through
re-authentication to the download.

## Verified (phase 1)

- **Unit tests:**
  - `test_platform_permissions.py`: the matrix, including that only the super
    admin manages operators and that an unknown role grants nothing;
  - `test_platform_tokens.py`: the session claim, and that a token without
    one is refused.
- **Integration tests on real Postgres, migrations applied:**
  `test_platform_admin_control.py` (14 tests) covers:
  - `/me` reports the role and permissions;
  - sign-out kills the token at once;
  - ending another of your own sessions, and 404 for someone else's;
  - a deactivated operator is refused at once;
  - Support and Finance get 403 on the audit log and on suspension, and each
    refusal is audited;
  - an Admin cannot manage operators;
  - suspension needs re-authentication, which refuses a wrong password and a
    replayed code;
  - a role change ends the target's sessions and is audited with
    before/after, role, address and user agent;
  - self-changes are refused;
  - deactivation ends sessions, and reactivation does not bring them back;
  - the last super admin is protected;
  - no secret fields appear in responses;
  - the audit view carries the request context.
- **Existing tests updated:** the existing E5 tests (auth, directory, health)
  were updated and pass. That is 46 platform tests in all.
- **Browser tests:** `platform-console.spec.ts` (Playwright, mocked API)
  covers:
  - re-auth then retry on suspend;
  - a Support operator sees no Operators or Audit tab and no suspend
    button;
  - a role change after re-authentication;
  - no self-management controls;
  - ending another session;
  - server-side sign-out;
  - the switched-off message.

## Not verified

- **No real browser run against the live API.** The console has not been
  used against the running stack with a real authenticator. The owner's
  existing operator becomes `super_admin` through the migration default, and
  must sign in again.
- **Concurrent demotion.** The guard for two super admins demoting each
  other at once relies on the row locks described above. No test runs the
  two requests concurrently.

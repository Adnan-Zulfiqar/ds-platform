"""ORM models.

Every model must be imported here. Alembic's autogenerate walks
``Base.metadata``, which is only populated as a side effect of importing the
module that defines the model — a model that is never imported is silently
omitted from migrations.
"""

from app.models.ai_prompt import AIPrompt, PromptExecution, PromptExecutionStatus
from app.models.analytics import AnalyticsDaily
from app.models.automation import (
    AutomationAction,
    AutomationRule,
    AutomationRun,
    AutomationSchedule,
)
from app.models.base import (
    Base,
    IdentifiedBase,
    ReferenceBase,
    SoftDeleteMixin,
    TenantMixin,
    TenantScopedBase,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
)
from app.models.billing import (
    FeatureFlag,
    TenantFeatureFlag,
    TenantSubscription,
    TrialFingerprint,
)
from app.models.category_import import CategoryImportItem, CategoryImportItemState
from app.models.ebay import (
    EbayComplianceNotification,
    EbayConnection,
    EbayConnectionStatus,
    EbayListingDefaults,
    NotificationProcessing,
    NotificationVerification,
)
from app.models.email_verification import EmailVerificationToken
from app.models.identity import IdentityProvider, UserIdentity
from app.models.integration import AliExpressConnection, IntegrationStatus
from app.models.inventory import (
    InventoryChange,
    InventoryChangeReason,
    InventorySyncRun,
    StockSettings,
)
from app.models.invitation import UserInvitation
from app.models.notification import Notification, NotificationEmailPreference, NotificationKind
from app.models.order import (
    FulfillmentStatus,
    Order,
    OrderEvent,
    OrderEventType,
    OrderItem,
    OrderSource,
    OrderSyncRun,
    PaymentStatus,
    Shipment,
    ShipmentStatus,
    SyncRunStatus,
    SyncTrigger,
    TrackingEvent,
)
from app.models.pipeline_bulk import (
    PipelineBulkItemState,
    PipelineBulkRun,
    PipelineBulkRunCancelRequest,
    PipelineBulkRunItem,
    PipelineBulkRunStatus,
)
from app.models.platform_admin import (
    PlatformAdmin,
    PlatformAdminAudit,
    PlatformAdminSession,
    PlatformAnnouncement,
    PlatformSetting,
    PlatformSupportSession,
)
from app.models.pricing import (
    PriceChange,
    PricingRule,
    PricingScope,
    PricingStrategy,
)
from app.models.product import (
    ImportStatus,
    Product,
    ProductAIStatus,
    ProductImage,
    ProductImport,
    ProductMarketplaceAttributes,
    ProductSource,
    ProductStatus,
    ProductVariant,
    ProductVersion,
    ProductVersionSource,
)
from app.models.refresh_token import RefreshToken
from app.models.role import Role, RoleName, UserRole
from app.models.rule_application import (
    ApplicationItemOutcome as ApplicationItemOutcome,
)
from app.models.rule_application import (
    ApplicationStatus as ApplicationStatus,
)
from app.models.rule_application import (
    RuleApplication as RuleApplication,
)
from app.models.rule_application import (
    RuleApplicationItem as RuleApplicationItem,
)
from app.models.shopify import ListingSyncStatus, ShopifyConnection, StoreListing
from app.models.store import Store, StorePlatform, StoreStatus
from app.models.supplier_order import FulfilmentSettings, SupplierOrder, SupplierOrderStatus
from app.models.tenant import Tenant, TenantStatus
from app.models.user import User

__all__ = [
    "AIPrompt",
    "AliExpressConnection",
    "AnalyticsDaily",
    "AutomationAction",
    "AutomationRule",
    "AutomationRun",
    "AutomationSchedule",
    "Base",
    "CategoryImportItem",
    "CategoryImportItemState",
    "EbayComplianceNotification",
    "EbayConnection",
    "EbayConnectionStatus",
    "EbayListingDefaults",
    "EmailVerificationToken",
    "FeatureFlag",
    "FulfillmentStatus",
    "FulfilmentSettings",
    "IdentifiedBase",
    "IdentityProvider",
    "ImportStatus",
    "IntegrationStatus",
    "InventoryChange",
    "InventoryChangeReason",
    "InventorySyncRun",
    "ListingSyncStatus",
    "Notification",
    "NotificationEmailPreference",
    "NotificationKind",
    "NotificationProcessing",
    "NotificationVerification",
    "Order",
    "OrderEvent",
    "OrderEventType",
    "OrderItem",
    "OrderSource",
    "OrderSyncRun",
    "PaymentStatus",
    "PipelineBulkItemState",
    "PipelineBulkRun",
    "PipelineBulkRunCancelRequest",
    "PipelineBulkRunItem",
    "PipelineBulkRunStatus",
    "PlatformAdmin",
    "PlatformAdminAudit",
    "PlatformAdminSession",
    "PlatformAnnouncement",
    "PlatformSetting",
    "PlatformSupportSession",
    "PriceChange",
    "PricingRule",
    "PricingScope",
    "PricingStrategy",
    "Product",
    "ProductAIStatus",
    "ProductImage",
    "ProductImport",
    "ProductMarketplaceAttributes",
    "ProductSource",
    "ProductStatus",
    "ProductVariant",
    "ProductVersion",
    "ProductVersionSource",
    "PromptExecution",
    "PromptExecutionStatus",
    "ReferenceBase",
    "RefreshToken",
    "Role",
    "RoleName",
    "Shipment",
    "ShipmentStatus",
    "ShopifyConnection",
    "SoftDeleteMixin",
    "StockSettings",
    "Store",
    "StoreListing",
    "StorePlatform",
    "StoreStatus",
    "SupplierOrder",
    "SupplierOrderStatus",
    "SyncRunStatus",
    "SyncTrigger",
    "Tenant",
    "TenantFeatureFlag",
    "TenantMixin",
    "TenantScopedBase",
    "TenantStatus",
    "TenantSubscription",
    "TimestampMixin",
    "TrackingEvent",
    "TrialFingerprint",
    "UUIDPrimaryKeyMixin",
    "User",
    "UserIdentity",
    "UserInvitation",
    "UserRole",
]

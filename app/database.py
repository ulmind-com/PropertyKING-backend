"""
PropertyKING — Database Connection
Async MongoDB connection using Motor driver.
"""

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from app.config import settings

# Global database client and database references
client: AsyncIOMotorClient = None
db: AsyncIOMotorDatabase = None


async def connect_to_database():
    """Initialize MongoDB connection and create indexes."""
    global client, db

    client = AsyncIOMotorClient(settings.MONGODB_URL)
    db = client[settings.DATABASE_NAME]

    # Create indexes for performance
    await create_indexes()

    print(f"[OK] Connected to MongoDB: {settings.DATABASE_NAME}")


async def close_database_connection():
    """Close MongoDB connection."""
    global client
    if client:
        client.close()
        print("[X] MongoDB connection closed")


async def create_indexes():
    """Create database indexes for optimal query performance."""
    # Users indexes
    await db.users.create_index("email", unique=True)
    await db.users.create_index([("location.coordinates", "2dsphere")])

    # Properties indexes
    # Drop old wrong geo index if exists, then create correct one
    try:
        await db.properties.drop_index("location.coordinates.coordinates_2dsphere")
    except Exception:
        pass
    await db.properties.create_index([("location.coordinates", "2dsphere")])
    await db.properties.create_index("status")
    await db.properties.create_index("property_type_id")
    await db.properties.create_index("listing_type")
    await db.properties.create_index("price")
    await db.properties.create_index("listed_by")
    await db.properties.create_index("slug", unique=True)
    await db.properties.create_index([
        ("status", 1),
        ("property_type_id", 1),
        ("listing_type", 1),
        ("price", 1)
    ])
    await db.properties.create_index([("status", 1), ("favorites_count", -1), ("created_at", -1)])
    await db.properties.create_index([("status", 1), ("views_count", -1)])
    await db.properties.create_index([("status", 1), ("created_at", -1)])

    # Property Types
    await db.property_types.create_index("slug", unique=True)
    await db.property_types.create_index("order")

    # Amenities
    await db.amenities.create_index("slug", unique=True)
    await db.amenities.create_index("category")

    # Inquiries
    await db.inquiries.create_index("property_id")
    await db.inquiries.create_index("user_id")
    await db.inquiries.create_index("lister_id")

    # Reviews
    await db.reviews.create_index("property_id")
    await db.reviews.create_index("user_id")

    # Notifications
    await db.notifications.create_index([("user_id", 1), ("is_read", 1)])
    await db.notifications.create_index("created_at")

    # Favorites
    await db.favorites.create_index([("user_id", 1), ("property_id", 1)], unique=True)

    # Saved Searches
    await db.saved_searches.create_index("user_id")

    # ─── Distressed property sync ───
    # Dedupe key for imported listings: one record per (provider, external id).
    # Sparse so the millions of user-created listings without a source are exempt.
    await db.properties.create_index(
        [("source.provider", 1), ("source.external_id", 1)],
        unique=True, sparse=True, name="source_dedupe"
    )
    await db.properties.create_index("distress.is_distressed")
    await db.properties.create_index("distress.type")
    await db.properties.create_index("claim.status")
    await db.properties.create_index("claim.claimed_by")
    await db.properties.create_index([("distress.is_distressed", 1), ("claim.status", 1), ("status", 1)])

    # Claims
    await db.property_claims.create_index([("property_id", 1), ("status", 1)])
    await db.property_claims.create_index([("user_id", 1), ("status", 1)])
    await db.property_claims.create_index("created_at")

    # Edit requests
    await db.property_edit_requests.create_index([("property_id", 1), ("status", 1)])
    await db.property_edit_requests.create_index([("user_id", 1), ("status", 1)])
    await db.property_edit_requests.create_index("created_at")

    # Sync run history
    await db.sync_runs.create_index("started_at")

    print("[OK] Database indexes created")


def get_database() -> AsyncIOMotorDatabase:
    """Get database instance."""
    return db

"""
PropertyKING — Property Routes
CRUD, search, filtering, geo-based queries, recommendations.
"""

from fastapi import APIRouter, HTTPException, status, Depends, Query
from bson import ObjectId
from typing import Optional, List
import math
import asyncio
import re

from app.database import get_database
from app.middleware.auth import get_current_user, get_current_user_optional, require_lister
from app.models.property import (
    PropertyCreate, PropertyUpdate, PropertyResponse,
    PropertyListResponse, PropertyStatus
)
from app.utils.helpers import now_utc, generate_unique_slug, miles_to_meters
from app.utils.cache import cache_get, cache_set, cache_invalidate_prefix
from app.services.geocoding import geocode_address

router = APIRouter(prefix="/properties", tags=["Properties"])


async def enrich_properties_batch(props: List[dict], current_user_id: str = None) -> List[dict]:
    """Batch-enrich a list of property documents using at most 4 bulk DB queries."""
    if not props:
        return props

    db = get_database()

    type_oids, amenity_oids, lister_oids, prop_ids = set(), set(), set(), []
    for p in props:
        prop_ids.append(str(p["_id"]))
        if p.get("property_type_id"):
            try:
                type_oids.add(ObjectId(p["property_type_id"]))
            except Exception:
                pass
        for aid in p.get("amenities") or []:
            try:
                amenity_oids.add(ObjectId(aid))
            except Exception:
                pass
        if p.get("listed_by"):
            try:
                lister_oids.add(ObjectId(p["listed_by"]))
            except Exception:
                pass

    async def _fetch_map(collection, oids, projection=None):
        if not oids:
            return {}
        cursor = collection.find({"_id": {"$in": list(oids)}}, projection)
        return {str(doc["_id"]): doc async for doc in cursor}

    async def _fetch_favs():
        if not current_user_id or not prop_ids:
            return set()
        cursor = db.favorites.find(
            {"user_id": current_user_id, "property_id": {"$in": prop_ids}},
            {"property_id": 1},
        )
        return {doc["property_id"] async for doc in cursor}

    types_map, amenities_map, listers_map, fav_set = await asyncio.gather(
        _fetch_map(db.property_types, type_oids, {"name": 1}),
        _fetch_map(db.amenities, amenity_oids, {"name": 1}),
        _fetch_map(db.users, lister_oids, {"full_name": 1, "avatar": 1, "lister_type": 1}),
        _fetch_favs(),
    )

    for p in props:
        ptid = str(p["property_type_id"]) if p.get("property_type_id") else ""
        pt = types_map.get(ptid)
        if pt:
            p["property_type_name"] = pt.get("name")
        elif p.get("property_type_id"):
            p["property_type_name"] = None

        names = []
        for aid in p.get("amenities") or []:
            am = amenities_map.get(str(aid))
            if am:
                names.append(am["name"])
            else:
                try:
                    ObjectId(aid)
                except Exception:
                    names.append(str(aid))
        p["amenity_names"] = names

        if p.get("listed_by"):
            lister = listers_map.get(str(p["listed_by"]))
            if lister:
                p["lister_name"] = lister.get("full_name")
                p["lister_avatar"] = lister.get("avatar")
                p["lister_type"] = lister.get("lister_type")

        p["is_favorited"] = str(p["_id"]) in fav_set

        claim = p.get("claim") or {}
        claim_status = claim.get("status", "unclaimed")
        p["is_claimable"] = bool(
            (p.get("source") or (p.get("distress") or {}).get("is_distressed"))
            and claim_status == "unclaimed"
        )
        p["is_owner"] = bool(
            current_user_id and str(claim.get("claimed_by") or p.get("listed_by")) == str(current_user_id)
        )

    return props


async def enrich_property(prop: dict, current_user_id: str = None) -> dict:
    """Enrich a single property document with type name, lister info, favorite status."""
    await enrich_properties_batch([prop], current_user_id)
    return prop


def build_property_response(prop: dict) -> PropertyResponse:
    """Build PropertyResponse from enriched DB doc."""
    return PropertyResponse(
        id=str(prop["_id"]),
        title=prop.get("title", ""),
        slug=prop.get("slug", ""),
        description=prop.get("description", ""),
        property_type_id=str(prop["property_type_id"]) if prop.get("property_type_id") else "",
        property_type_name=prop.get("property_type_name"),
        listing_type=prop.get("listing_type", "sale"),
        status=prop.get("status", "pending"),
        price=prop.get("price", 0),
        price_unit=prop.get("price_unit", "total"),
        currency=prop.get("currency", "USD"),
        details=prop.get("details", {}),
        amenities=prop.get("amenities", []),
        amenity_names=prop.get("amenity_names", []),
        location=prop.get("location", {}),
        images=prop.get("images", []),
        video_url=prop.get("video_url"),
        floor_plan_url=prop.get("floor_plan_url"),
        floor_plan_urls=prop.get("floor_plan_urls", []),
        listed_by=str(prop["listed_by"]) if prop.get("listed_by") else "",
        lister_name=prop.get("lister_name"),
        lister_avatar=prop.get("lister_avatar"),
        lister_type=prop.get("lister_type"),
        contact_phone=prop.get("contact_phone"),
        contact_email=prop.get("contact_email"),
        admin_review=prop.get("admin_review"),
        source=prop.get("source"),
        distress=prop.get("distress"),
        claim=prop.get("claim"),
        has_pending_edit=prop.get("has_pending_edit", False),
        is_claimable=prop.get("is_claimable", False),
        is_owner=prop.get("is_owner", False),
        views_count=prop.get("views_count", 0),
        favorites_count=prop.get("favorites_count", 0),
        inquiries_count=prop.get("inquiries_count", 0),
        is_favorited=prop.get("is_favorited", False),
        listed_at=prop.get("listed_at"),
        created_at=prop.get("created_at"),
        updated_at=prop.get("updated_at")
    )


@router.get("", response_model=PropertyListResponse)
async def list_properties(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = None,
    property_type_id: Optional[str] = None,
    listing_type: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    bedrooms_min: Optional[int] = None,
    bathrooms_min: Optional[float] = None,
    min_sqft: Optional[int] = None,
    max_sqft: Optional[int] = None,
    min_views: Optional[int] = None,
    city: Optional[str] = None,
    state: Optional[str] = None,
    zip_code: Optional[str] = None,
    amenities: Optional[str] = None,
    is_distressed: Optional[bool] = None,
    distress_type: Optional[str] = None,
    claim_status: Optional[str] = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    current_user: Optional[dict] = Depends(get_current_user_optional)
):
    """List active properties with filters, search, and pagination."""
    db = get_database()
    query = {"status": "active"}

    if search:
        query["$or"] = [
            {"title": {"$regex": search, "$options": "i"}},
            {"description": {"$regex": search, "$options": "i"}},
            {"location.city": {"$regex": search, "$options": "i"}},
            {"location.neighborhood": {"$regex": search, "$options": "i"}}
        ]
    if property_type_id:
        try:
            # Properties may store property_type_id as string or ObjectId — match both
            query["property_type_id"] = {"$in": [property_type_id, ObjectId(property_type_id)]}
        except Exception:
            query["property_type_id"] = property_type_id
    if listing_type:
        query["listing_type"] = listing_type
    if min_price is not None:
        query["price"] = query.get("price", {})
        query["price"]["$gte"] = min_price
    if max_price is not None:
        query["price"] = query.get("price", {})
        query["price"]["$lte"] = max_price
    # Exact match — selecting "2" returns properties with exactly 2 bedrooms/bathrooms, not 2+
    if bedrooms_min is not None:
        query["details.bedrooms"] = bedrooms_min
    if bathrooms_min is not None:
        query["details.bathrooms"] = bathrooms_min
    if min_sqft is not None:
        query["details.total_sqft"] = query.get("details.total_sqft", {})
        query["details.total_sqft"]["$gte"] = min_sqft
    if max_sqft is not None:
        query["details.total_sqft"] = query.get("details.total_sqft", {})
        query["details.total_sqft"]["$lte"] = max_sqft
    if min_views is not None:
        query["views_count"] = {"$gte": min_views}
    if city:
        query["location.city"] = {"$regex": city, "$options": "i"}
    if state:
        query["location.state"] = state.upper()
    if zip_code:
        query["location.zip_code"] = zip_code
    if amenities:
        # Check if the property has ALL of the requested amenities
        am_list = amenities.split(",")
        query["amenities"] = {"$all": am_list}
    # Distressed filters
    if is_distressed is not None:
        query["distress.is_distressed"] = True if is_distressed else {"$ne": True}
    if distress_type:
        query["distress.type"] = {"$in": distress_type.split(",")}
    if claim_status:
        query["claim.status"] = claim_status

    sort_field = sort_by if sort_by in [
        "price", "created_at", "details.total_sqft", "views_count", "favorites_count",
        "distress.estimated_equity", "distress.auction_date"
    ] else "created_at"
    sort_dir = -1 if sort_order == "desc" else 1

    total = await db.properties.count_documents(query)
    skip = (page - 1) * limit

    cursor = db.properties.find(query).sort(sort_field, sort_dir).skip(skip).limit(limit)
    raw_props = await cursor.to_list(length=limit)
    current_user_id = current_user["_id"] if current_user else None
    enriched_props = await enrich_properties_batch(raw_props, current_user_id)
    properties = [build_property_response(p) for p in enriched_props]

    return PropertyListResponse(
        properties=properties,
        total=total,
        page=page,
        limit=limit,
        total_pages=math.ceil(total / limit) if limit > 0 else 0
    )


@router.get("/nearby", response_model=PropertyListResponse)
async def nearby_properties(
    lat: float = Query(...),
    lng: float = Query(...),
    radius_miles: float = Query(25, ge=0.1, le=100),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    property_type_id: Optional[str] = None,
    listing_type: Optional[str] = None,
    current_user: Optional[dict] = Depends(get_current_user_optional)
):
    """Get properties near a location."""
    db = get_database()

    query = {
        "status": "active",
        "location.coordinates": {
            "$nearSphere": {
                "$geometry": {"type": "Point", "coordinates": [lng, lat]},
                "$maxDistance": miles_to_meters(radius_miles)
            }
        }
    }

    if property_type_id:
        query["property_type_id"] = property_type_id
    if listing_type:
        query["listing_type"] = listing_type

    # count_documents doesn't support $nearSphere, so we fetch and count
    cursor = db.properties.find(query).limit(limit * page)
    all_results = []
    current_user_id = current_user["_id"] if current_user else None

    async for prop in cursor:
        all_results.append(prop)

    total = len(all_results)
    skip = (page - 1) * limit
    paged = all_results[skip:skip + limit]

    enriched_paged = await enrich_properties_batch(paged, current_user_id)
    properties = [build_property_response(p) for p in enriched_paged]

    return PropertyListResponse(
        properties=properties, total=total, page=page, limit=limit,
        total_pages=math.ceil(total / limit) if limit > 0 else 0
    )


@router.get("/my-listings", response_model=PropertyListResponse)
async def my_listings(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user)
):
    """Get properties listed by current user."""
    db = get_database()
    query = {"listed_by": {"$in": [str(current_user["_id"]), current_user["_id"]]}}

    total = await db.properties.count_documents(query)
    skip = (page - 1) * limit

    cursor = db.properties.find(query).sort("created_at", -1).skip(skip).limit(limit)
    raw_props = await cursor.to_list(length=limit)
    enriched = await enrich_properties_batch(raw_props, current_user["_id"])
    properties = [build_property_response(p) for p in enriched]

    return PropertyListResponse(
        properties=properties,
        total=total,
        page=page,
        limit=limit,
        total_pages=math.ceil(total / limit) if limit > 0 else 0
    )


@router.get("/my-listings/stats")
async def my_listings_stats(current_user: dict = Depends(get_current_user)):
    """Get aggregate stats for current user's listings. Lightweight endpoint."""
    db = get_database()
    query = {"listed_by": {"$in": [str(current_user["_id"]), current_user["_id"]]}}

    total = await db.properties.count_documents(query)

    pipeline = [
        {"$match": query},
        {"$group": {
            "_id": None,
            "total_views": {"$sum": "$views_count"},
            "total_inquiries": {"$sum": "$inquiries_count"}
        }}
    ]
    agg = await db.properties.aggregate(pipeline).to_list(length=1)

    return {
        "total_properties": total,
        "total_views": agg[0]["total_views"] if agg else 0,
        "total_inquiries": agg[0]["total_inquiries"] if agg else 0
    }


@router.get("/top-viewed", response_model=PropertyListResponse)
async def top_viewed_properties(
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    exclude_ids: Optional[str] = Query(None, description="Comma-separated property IDs to exclude"),
    current_user: Optional[dict] = Depends(get_current_user_optional)
):
    """Get properties sorted by most views. Only genuinely-viewed properties (views > 0)."""
    current_user_id = current_user["_id"] if current_user else None
    cache_key = f"properties:top_viewed:{page}:{limit}" if (not current_user_id and not exclude_ids) else None
    if cache_key:
        cached = cache_get(cache_key)
        if cached is not None:
            return cached

    db = get_database()
    query = {"status": "active", "views_count": {"$gt": 0}}

    if exclude_ids:
        ids_to_exclude = [eid.strip() for eid in exclude_ids.split(",") if eid.strip()]
        obj_ids = []
        for eid in ids_to_exclude:
            try:
                obj_ids.append(ObjectId(eid))
            except Exception:
                pass
        if obj_ids:
            query["_id"] = {"$nin": obj_ids}

    skip = (page - 1) * limit
    total, raw_props = await asyncio.gather(
        db.properties.count_documents(query),
        db.properties.find(query).sort("views_count", -1).skip(skip).limit(limit).to_list(length=limit),
    )

    enriched = await enrich_properties_batch(raw_props, current_user_id)
    properties = [build_property_response(p) for p in enriched]

    resp = PropertyListResponse(
        properties=properties, total=total, page=page, limit=limit,
        total_pages=math.ceil(total / limit) if limit > 0 else 0
    )
    if cache_key:
        cache_set(cache_key, resp, ttl_seconds=120)
    return resp


@router.get("/recommendations", response_model=PropertyListResponse)
async def recommended_properties(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    exclude_ids: Optional[str] = Query(None, description="Comma-separated property IDs to exclude"),
    current_user: Optional[dict] = Depends(get_current_user_optional)
):
    """Get recommended/featured properties, excluding specified IDs."""
    current_user_id = current_user["_id"] if current_user else None
    cache_key = f"properties:recs:{page}:{limit}" if (not current_user_id and not exclude_ids) else None
    if cache_key:
        cached = cache_get(cache_key)
        if cached is not None:
            return cached

    db = get_database()
    query = {"status": "active"}

    if exclude_ids:
        ids_to_exclude = [eid.strip() for eid in exclude_ids.split(",") if eid.strip()]
        obj_ids = []
        for eid in ids_to_exclude:
            try:
                obj_ids.append(ObjectId(eid))
            except Exception:
                pass
        if obj_ids:
            query["_id"] = {"$nin": obj_ids}

    skip = (page - 1) * limit
    total, raw_props = await asyncio.gather(
        db.properties.count_documents(query),
        db.properties.find(query).sort([
            ("favorites_count", -1), ("created_at", -1)
        ]).skip(skip).limit(limit).to_list(length=limit),
    )

    enriched = await enrich_properties_batch(raw_props, current_user_id)
    properties = [build_property_response(p) for p in enriched]

    resp = PropertyListResponse(
        properties=properties, total=total, page=page, limit=limit,
        total_pages=math.ceil(total / limit) if limit > 0 else 0
    )
    if cache_key:
        cache_set(cache_key, resp, ttl_seconds=120)
    return resp





@router.get("/map-pins")
async def map_pins(
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    radius_miles: float = Query(50, ge=0.1, le=500),
    city: Optional[str] = None,
    state: Optional[str] = None,
    listing_type: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    is_distressed: Optional[bool] = None,
    limit: int = Query(2000, ge=1, le=5000),
):
    """
    Slim payload for map markers.

    The regular listing endpoints return the full property document, which is
    far too heavy to send a whole city's worth of. This returns only what a
    marker needs, so the map can show every match instead of the first page.
    """
    db = get_database()

    query: dict = {"status": "active", "location.coordinates.coordinates.0": {"$ne": 0}}
    if city:
        query["location.city"] = {"$regex": f"^{re.escape(city)}$", "$options": "i"}
    if state:
        query["location.state"] = state.upper()
    if listing_type:
        query["listing_type"] = listing_type
    if is_distressed is not None:
        query["distress.is_distressed"] = is_distressed
    if min_price is not None or max_price is not None:
        query["price"] = {}
        if min_price is not None:
            query["price"]["$gte"] = min_price
        if max_price is not None:
            query["price"]["$lte"] = max_price

    if lat is not None and lng is not None:
        query["location.coordinates"] = {
            "$geoWithin": {"$centerSphere": [[lng, lat], radius_miles / 3963.2]}
        }

    projection = {
        "title": 1, "slug": 1, "price": 1, "price_unit": 1, "listing_type": 1,
        "location.city": 1, "location.state": 1, "location.address": 1,
        "location.coordinates": 1, "details.bedrooms": 1, "details.bathrooms": 1,
        "details.total_sqft": 1, "images": {"$slice": 1}, "distress.type": 1,
    }

    pins = []
    async for p in db.properties.find(query, projection).limit(limit):
        coords = ((p.get("location") or {}).get("coordinates") or {}).get("coordinates") or [0, 0]
        images = p.get("images") or []
        image = None
        if images:
            first = images[0]
            image = first.get("url") if isinstance(first, dict) else first
        loc = p.get("location") or {}
        d = p.get("details") or {}
        pins.append({
            "id": str(p["_id"]),
            "slug": p.get("slug"),
            "title": p.get("title"),
            "price": p.get("price", 0),
            "price_unit": p.get("price_unit", "total"),
            "listing_type": p.get("listing_type"),
            "lat": coords[1], "lng": coords[0],
            "city": loc.get("city"), "state": loc.get("state"), "address": loc.get("address"),
            "bedrooms": d.get("bedrooms"), "bathrooms": d.get("bathrooms"),
            "total_sqft": d.get("total_sqft"),
            "image": image,
            "distress_type": (p.get("distress") or {}).get("type"),
        })

    return {"pins": pins, "count": len(pins), "capped": len(pins) >= limit}


@router.get("/locations")
async def location_suggestions(
    q: Optional[str] = Query(None, description="Partial city name"),
    limit: int = Query(8, ge=1, le=25),
):
    """
    Typeahead over the cities we actually have listings in.

    A general-purpose geocoder will happily suggest places with no inventory,
    which sends the user to an empty result page. These come from the live
    listings instead, so every suggestion has properties behind it.
    """
    db = get_database()

    match: dict = {"status": "active", "location.city": {"$nin": [None, ""]}}
    if q and q.strip():
        # Anchored so "au" offers Austin/Aurora rather than every city
        # containing those letters somewhere.
        match["location.city"] = {"$regex": f"^{re.escape(q.strip())}", "$options": "i"}

    rows = await db.properties.aggregate([
        {"$match": match},
        {"$group": {
            "_id": {"city": "$location.city", "state": "$location.state"},
            "count": {"$sum": 1},
            "lat": {"$first": {"$arrayElemAt": ["$location.coordinates.coordinates", 1]}},
            "lng": {"$first": {"$arrayElemAt": ["$location.coordinates.coordinates", 0]}},
        }},
        {"$sort": {"count": -1}},
        {"$limit": limit},
    ]).to_list(limit)

    return {"locations": [
        {
            "city": r["_id"]["city"],
            "state": r["_id"]["state"],
            "label": ", ".join(p for p in [r["_id"]["city"], r["_id"]["state"]] if p),
            "count": r["count"],
            "lat": r.get("lat"),
            "lng": r.get("lng"),
        }
        for r in rows if r["_id"].get("city")
    ]}


@router.get("/{slug}", response_model=PropertyResponse)
async def get_property(slug: str, current_user: Optional[dict] = Depends(get_current_user_optional)):
    """Get property details by slug."""
    db = get_database()

    prop = await db.properties.find_one({"slug": slug})
    if not prop:
        try:
            prop = await db.properties.find_one({"_id": ObjectId(slug)})
        except Exception:
            pass

    if not prop:
        raise HTTPException(status_code=404, detail="Property not found")

    # Increment views
    await db.properties.update_one({"_id": prop["_id"]}, {"$inc": {"views_count": 1}})

    # Track who viewed (logged-in users only, don't track lister viewing own property)
    current_user_id = current_user["_id"] if current_user else None
    if current_user_id and str(current_user_id) != str(prop.get("listed_by")):
        await db.property_views.update_one(
            {"property_id": str(prop["_id"]), "user_id": current_user_id},
            {"$set": {
                "property_id": str(prop["_id"]),
                "user_id": current_user_id,
                "user_name": current_user.get("full_name"),
                "user_email": current_user.get("email"),
                "user_phone": current_user.get("phone"),
                "user_avatar": current_user.get("avatar"),
                "last_viewed_at": now_utc(),
            }, "$inc": {"view_count": 1}, "$setOnInsert": {"first_viewed_at": now_utc()}},
            upsert=True
        )

    prop = await enrich_property(prop, current_user_id)

    return build_property_response(prop)


@router.post("", response_model=PropertyResponse, status_code=status.HTTP_201_CREATED)
async def create_property(data: PropertyCreate, current_user: dict = Depends(get_current_user)):
    """Create a new property listing."""
    db = get_database()

    # Validate property type exists
    try:
        pt = await db.property_types.find_one({"_id": ObjectId(data.property_type_id), "is_active": True})
    except Exception:
        pt = None
    if not pt:
        raise HTTPException(status_code=400, detail="Invalid property type")

    # Generate unique slug
    slug = await generate_unique_slug(db.properties, data.title)

    # Geocode address if coordinates not provided
    location_data = data.location.model_dump()
    coords = location_data.get("coordinates", {}).get("coordinates", [0, 0])
    if coords == [0, 0] or coords == [0.0, 0.0]:
        geo = await geocode_address(
            data.location.address, data.location.city,
            data.location.state, data.location.zip_code
        )
        if geo:
            location_data["coordinates"] = {
                "type": "Point",
                "coordinates": [geo["lng"], geo["lat"]]
            }

    prop_doc = {
        "title": data.title,
        "slug": slug,
        "description": data.description,
        "property_type_id": data.property_type_id,
        "listing_type": data.listing_type,
        "status": "pending",
        "price": data.price,
        "price_unit": data.price_unit,
        "currency": "USD",
        "details": data.details.model_dump(),
        "amenities": data.amenities,
        "location": location_data,
        "images": [img.model_dump() for img in data.images],
        "video_url": data.video_url,
        "floor_plan_url": data.floor_plan_url,
        "floor_plan_urls": data.floor_plan_urls or [],
        "listed_by": current_user["_id"],
        "contact_phone": data.contact_phone or current_user.get("phone"),
        "contact_email": data.contact_email or current_user.get("email"),
        "admin_review": None,
        "views_count": 0,
        "favorites_count": 0,
        "inquiries_count": 0,
        "listed_at": None,
        "created_at": now_utc(),
        "updated_at": now_utc()
    }

    result = await db.properties.insert_one(prop_doc)
    prop_doc["_id"] = result.inserted_id
    cache_invalidate_prefix("properties:")
    cache_invalidate_prefix("property_types:")

    prop_doc = await enrich_property(prop_doc, current_user["_id"])
    return build_property_response(prop_doc)


@router.put("/{property_id}/toggle-status")
async def toggle_property_status(property_id: str, current_user: dict = Depends(get_current_user)):
    """Toggle property between active and inactive. Owner only."""
    db = get_database()

    try:
        prop = await db.properties.find_one({"_id": ObjectId(property_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid property ID")

    if not prop:
        raise HTTPException(status_code=404, detail="Property not found")

    if str(prop.get("listed_by")) != str(current_user["_id"]) and current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")

    current_status = prop.get("status", "active")
    # Anything that is not "inactive" gets toggled to "inactive", and vice versa
    new_status = "inactive" if current_status != "inactive" else "active"

    await db.properties.update_one(
        {"_id": ObjectId(property_id)},
        {"$set": {"status": new_status, "updated_at": now_utc()}}
    )
    cache_invalidate_prefix("properties:")
    cache_invalidate_prefix("property_types:")

    return {"message": f"Property is now {new_status}", "status": new_status, "success": True}


async def _queue_edit_request(prop: dict, changes: dict, current_user: dict) -> PropertyResponse:
    """
    Store an owner's proposed changes for admin review instead of applying them.
    Returns the *unchanged* listing with `has_pending_edit` set, so clients can
    show "waiting for approval" without a separate request.
    """
    from app.routes.claims import build_diff, BLOCKED_EDIT_FIELDS

    db = get_database()
    property_id = str(prop["_id"])

    changes = {k: v for k, v in changes.items() if k not in BLOCKED_EDIT_FIELDS}
    diff = build_diff(prop, changes)
    if not diff:
        raise HTTPException(status_code=400, detail="Nothing changed")

    existing = await db.property_edit_requests.find_one(
        {"property_id": property_id, "status": "pending"}
    )
    if existing:
        # Replace the previous draft rather than blocking the owner
        await db.property_edit_requests.update_one(
            {"_id": existing["_id"]},
            {"$set": {"changes": changes, "diff": diff, "created_at": now_utc()}},
        )
    else:
        await db.property_edit_requests.insert_one({
            "property_id": property_id,
            "user_id": str(current_user["_id"]),
            "status": "pending",
            "changes": changes,
            "diff": diff,
            "note": None,
            "rejection_reason": None,
            "reviewed_by": None,
            "reviewed_at": None,
            "created_at": now_utc(),
        })

    await db.properties.update_one({"_id": prop["_id"]}, {"$set": {"has_pending_edit": True}})

    prop["has_pending_edit"] = True
    prop = await enrich_property(prop, current_user["_id"])
    return build_property_response(prop)


@router.put("/{property_id}", response_model=PropertyResponse)
async def update_property(property_id: str, data: PropertyUpdate, current_user: dict = Depends(get_current_user)):
    """Update a property listing."""
    db = get_database()

    try:
        prop = await db.properties.find_one({"_id": ObjectId(property_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid property ID")

    if not prop:
        raise HTTPException(status_code=404, detail="Property not found")

    # Only owner or admin can update
    if str(prop.get("listed_by")) != str(current_user["_id"]) and current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")

    # A claimed listing is owned by its claimant but still moderated: their edits
    # are queued for admin approval rather than written straight to the live doc.
    # Admins keep the direct-write path so they can fix listings immediately.
    is_claimed = (prop.get("claim") or {}).get("status") == "claimed"
    if is_claimed and current_user.get("role") != "admin":
        # exclude_unset (not exclude_none): PropertyDetails/PropertyLocation have
        # defaults for every field, so dumping a partially-filled `details` would
        # otherwise reset everything the caller did not mention — e.g. editing
        # bedrooms would silently zero out garage_spaces.
        changes = data.model_dump(exclude_unset=True, mode="json")
        changes.pop("status", None)
        return await _queue_edit_request(prop, changes, current_user)

    update_data = {}
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is None:
            continue
        if field == "details" and value:
            # Merge, don't replace — same defaults problem as above
            for sub_key, sub_val in value.items():
                update_data[f"details.{sub_key}"] = sub_val
        elif field == "location" and value:
            for sub_key, sub_val in value.items():
                update_data[f"location.{sub_key}"] = sub_val
        elif field == "images" and value:
            update_data["images"] = [img if isinstance(img, dict) else img.model_dump() for img in value]
        else:
            update_data[field] = value

    update_data["updated_at"] = now_utc()

    await db.properties.update_one(
        {"_id": ObjectId(property_id)},
        {"$set": update_data}
    )
    cache_invalidate_prefix("properties:")

    updated = await db.properties.find_one({"_id": ObjectId(property_id)})
    updated = await enrich_property(updated, current_user["_id"])
    return build_property_response(updated)




@router.delete("/{property_id}", response_model=dict)
async def delete_property(property_id: str, current_user: dict = Depends(get_current_user)):
    """Delete a property listing."""
    db = get_database()

    try:
        prop = await db.properties.find_one({"_id": ObjectId(property_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid property ID")

    if not prop:
        raise HTTPException(status_code=404, detail="Property not found")

    if str(prop.get("listed_by")) != str(current_user["_id"]) and current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Not authorized")

    await db.properties.delete_one({"_id": ObjectId(property_id)})
    await db.favorites.delete_many({"property_id": property_id})
    await db.inquiries.delete_many({"property_id": property_id})
    await db.reviews.delete_many({"property_id": property_id})
    await db.property_views.delete_many({"property_id": property_id})
    cache_invalidate_prefix("properties:")
    cache_invalidate_prefix("property_types:")

    return {"message": "Property deleted", "success": True}



@router.get("/{property_id}/viewers")
async def get_property_viewers(
    property_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user)
):
    """Get users who viewed a property (leads). Only property owner or admin can see."""
    db = get_database()

    try:
        prop = await db.properties.find_one({"_id": ObjectId(property_id)})
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid property ID")

    if not prop:
        raise HTTPException(status_code=404, detail="Property not found")

    if str(prop.get("listed_by")) != str(current_user["_id"]) and current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Not authorized to view leads")

    total = await db.property_views.count_documents({"property_id": property_id})
    skip = (page - 1) * limit

    cursor = db.property_views.find({"property_id": property_id}).sort("last_viewed_at", -1).skip(skip).limit(limit)
    viewers = []

    async for v in cursor:
        viewers.append({
            "user_id": v.get("user_id"),
            "user_name": v.get("user_name"),
            "user_email": v.get("user_email"),
            "user_phone": v.get("user_phone"),
            "user_avatar": v.get("user_avatar"),
            "view_count": v.get("view_count", 1),
            "first_viewed_at": v.get("first_viewed_at"),
            "last_viewed_at": v.get("last_viewed_at"),
        })

    return {
        "viewers": viewers,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": math.ceil(total / limit) if limit > 0 else 0
    }

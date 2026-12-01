import asyncio
import json
from typing import List, Optional
from uuid import UUID, uuid4
import asyncpg
from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import JSONResponse

from app.schemas import (
    TravelPlanCreate,
    TravelPlanUpdate,
    TravelPlanResponse,
    LocationResponse,
)
from app.database import (
    get_shard_key,
    get_shard_connection,
    reload_mapping_if_needed,
    shard_pools,
)

router = APIRouter(
    prefix="/api/travel-plans",
    tags=["Travel Plans"],
)


def _build_plan_metadata(plan: TravelPlanCreate | TravelPlanUpdate) -> str:
    merged = {
        k: v
        for k, v in {
            "description": plan.description,
            "currency": plan.currency,
            "is_public": plan.is_public,
        }.items()
        if v is not None
    }
    if plan.metadata:
        merged.update(plan.metadata)
    return json.dumps(merged, default=str)


async def _run_on_shard(shard_key: str, fn):
    try:
        async with get_shard_connection(shard_key) as conn:
            return await fn(conn)
    except asyncpg.InsufficientPrivilegeError:
        await reload_mapping_if_needed(shard_key)
        async with get_shard_connection(shard_key) as conn:
            return await fn(conn)


@router.post("", response_model=TravelPlanResponse, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=TravelPlanResponse, status_code=status.HTTP_201_CREATED)
async def create_travel_plan(plan: TravelPlanCreate):
    plan_id = uuid4()
    shard_key = get_shard_key(plan_id)
    metadata_json = _build_plan_metadata(plan)

    async def _insert(conn):
        query = """
            INSERT INTO travel_plans (id, title, description, start_date, end_date, budget, currency, is_public, metadata)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
            RETURNING *;
        """
        row = await conn.fetchrow(
            query,
            plan_id,
            plan.title,
            plan.description,
            plan.start_date,
            plan.end_date,
            plan.budget,
            plan.currency,
            plan.is_public,
            metadata_json,
        )
        return TravelPlanResponse.model_validate(dict(row))

    return await _run_on_shard(shard_key, _insert)


@router.get("", response_model=List[TravelPlanResponse])
@router.get("/", response_model=List[TravelPlanResponse])
async def get_travel_plans(
    limit: Optional[int] = None,
    offset: Optional[int] = None,
):
    async def _fetch_from_shard(shard_key: str):
        async def _query(conn):
            return await conn.fetch("SELECT * FROM travel_plans;")
        return await _run_on_shard(shard_key, _query)

    results = await asyncio.gather(*(_fetch_from_shard(k) for k in shard_pools.keys()))
    all_rows = [row for shard_rows in results for row in shard_rows]
    all_rows.sort(key=lambda r: r["created_at"], reverse=True)

    if offset is not None:
        all_rows = all_rows[offset:]
    if limit is not None:
        all_rows = all_rows[:limit]

    return [TravelPlanResponse.model_validate(dict(row)) for row in all_rows]


@router.get("/search", response_model=List[TravelPlanResponse])
async def search_travel_plans_by_jsonb(
    filter_json: str = Query(
        default='{"is_public": true}',
        description="JSONB-фільтр для пошуку за допомогою GIN-індексу (оператор @>)",
    ),
    limit: int = Query(default=20, ge=1, le=200),
):
    try:
        parsed_filter = json.loads(filter_json)
        if not isinstance(parsed_filter, dict):
            raise ValueError("Filter must be a JSON object")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid JSONB filter: {exc}",
        )

    serialized_filter = json.dumps(parsed_filter)

    async def _search_shard(shard_key: str):
        async def _query(conn):
            return await conn.fetch(
                "SELECT * FROM travel_plans WHERE metadata @> CAST($1 AS jsonb) ORDER BY created_at DESC LIMIT $2;",
                serialized_filter,
                limit,
            )
        return await _run_on_shard(shard_key, _query)

    all_shard_keys = list("0123456789abcdef")
    results = await asyncio.gather(*(_search_shard(k) for k in all_shard_keys))
    all_rows = [row for shard_rows in results for row in shard_rows]
    all_rows.sort(key=lambda r: r["created_at"], reverse=True)
    return [TravelPlanResponse.model_validate(dict(row)) for row in all_rows[:limit]]


@router.get("/{plan_id}")
@router.get("/{plan_id}/")
async def get_travel_plan(plan_id: UUID):
    shard_key = get_shard_key(plan_id)

    async def _fetch_one(conn):
        plan_row = await conn.fetchrow("SELECT * FROM travel_plans WHERE id = $1;", plan_id)
        if not plan_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Travel plan not found",
            )

        loc_rows = await conn.fetch(
            "SELECT * FROM locations WHERE travel_plan_id = $1 ORDER BY visit_order ASC;",
            plan_id,
        )
        result = TravelPlanResponse.model_validate(dict(plan_row)).model_dump()
        result["locations"] = [
            LocationResponse.model_validate(dict(loc)).model_dump()
            for loc in loc_rows
        ]
        return result

    return await _run_on_shard(shard_key, _fetch_one)


@router.put("/{plan_id}", response_model=TravelPlanResponse)
@router.put("/{plan_id}/", response_model=TravelPlanResponse)
async def update_travel_plan(plan_id: UUID, plan: TravelPlanUpdate):
    shard_key = get_shard_key(plan_id)
    metadata_json = _build_plan_metadata(plan)

    async def _update(conn):
        update_query = """
            UPDATE travel_plans
            SET title = $1, description = $2, start_date = $3, end_date = $4,
                budget = $5, currency = $6, is_public = $7, metadata = $8::jsonb,
                version = version + 1
            WHERE id = $9 AND version = $10
            RETURNING *;
        """
        updated_row = await conn.fetchrow(
            update_query,
            plan.title,
            plan.description,
            plan.start_date,
            plan.end_date,
            plan.budget,
            plan.currency,
            plan.is_public,
            metadata_json,
            plan_id,
            plan.version,
        )

        if not updated_row:
            current_version = await conn.fetchval(
                "SELECT version FROM travel_plans WHERE id = $1;",
                plan_id,
            )
            if current_version is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Travel plan not found",
                )
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "error": "Conflict: The travel plan has been modified",
                    "current_version": current_version,
                },
            )

        return TravelPlanResponse.model_validate(dict(updated_row))

    return await _run_on_shard(shard_key, _update)


@router.delete("/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
@router.delete("/{plan_id}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_travel_plan(plan_id: UUID):
    shard_key = get_shard_key(plan_id)

    async def _delete(conn):
        deleted_id = await conn.fetchval(
            "DELETE FROM travel_plans WHERE id = $1 RETURNING id;",
            plan_id,
        )
        if not deleted_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Travel plan not found",
            )
        return None

    return await _run_on_shard(shard_key, _delete)
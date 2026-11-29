from typing import Optional
from uuid import UUID, uuid4
import asyncpg
from fastapi import APIRouter, HTTPException, status, Query
from fastapi.responses import JSONResponse

from app.schemas import LocationCreate, LocationUpdate, LocationResponse
from app.database import (
    get_shard_key,
    get_shard_connection,
    reload_mapping_if_needed,
)

router = APIRouter(tags=["Locations"])


async def _run_on_shard(shard_key: str, fn):
    try:
        async with get_shard_connection(shard_key) as conn:
            return await fn(conn)
    except asyncpg.InsufficientPrivilegeError:
        await reload_mapping_if_needed(shard_key)
        async with get_shard_connection(shard_key) as conn:
            return await fn(conn)


@router.post("/api/travel-plans/{plan_id}/locations", response_model=LocationResponse, status_code=status.HTTP_201_CREATED)
async def add_location(plan_id: UUID, location: LocationCreate):
    shard_key = get_shard_key(plan_id)
    location_id = UUID(str(uuid4())[:-1] + shard_key)

    async def _insert(conn):
        async with conn.transaction():
            plan = await conn.fetchrow(
                "UPDATE travel_plans SET version = version + 1 WHERE id = $1 RETURNING id;",
                plan_id,
            )
            if not plan:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Travel plan not found",
                )

            next_order = await conn.fetchval(
                "SELECT COALESCE(MAX(visit_order), 0) + 1 FROM locations WHERE travel_plan_id = $1;",
                plan_id,
            )

            insert_query = """
                INSERT INTO locations (id, travel_plan_id, name, address, latitude, longitude, arrival_date, departure_date, budget, notes, visit_order)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                RETURNING *;
            """
            row = await conn.fetchrow(
                insert_query,
                location_id,
                plan_id,
                location.name,
                location.address,
                location.latitude,
                location.longitude,
                location.arrival_date,
                location.departure_date,
                location.budget,
                location.notes,
                next_order,
            )
            return LocationResponse.model_validate(dict(row))

    return await _run_on_shard(shard_key, _insert)


@router.put("/api/locations/{location_id}", response_model=LocationResponse)
@router.put("/locations/{location_id}", response_model=LocationResponse)
async def update_location(location_id: UUID, location: LocationUpdate):
    if location.arrival_date and location.departure_date:
        if location.departure_date < location.arrival_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="departure_date cannot be earlier than arrival_date",
            )

    if location.budget is not None and location.budget < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="budget cannot be negative",
        )

    shard_key = get_shard_key(location_id)

    async def _update(conn):
        try:
            async with conn.transaction():
                loc = await conn.fetchrow(
                    "SELECT id, travel_plan_id FROM locations WHERE id = $1 FOR UPDATE;",
                    location_id,
                )
                if not loc:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Location not found",
                    )

                plan_id = loc["travel_plan_id"]

                if location.plan_version is not None:
                    update_plan = await conn.fetchrow(
                        """
                        UPDATE travel_plans
                        SET version = version + 1
                        WHERE id = $1 AND version = $2
                        RETURNING version;
                        """,
                        plan_id,
                        location.plan_version,
                    )

                    if not update_plan:
                        current_plan_version = await conn.fetchval(
                            "SELECT version FROM travel_plans WHERE id = $1;",
                            plan_id,
                        )
                        if current_plan_version is None:
                            raise HTTPException(
                                status_code=status.HTTP_404_NOT_FOUND,
                                detail="Parent travel plan not found",
                            )
                        return JSONResponse(
                            status_code=status.HTTP_409_CONFLICT,
                            content={
                                "error": "Conflict: Parent travel plan has been modified",
                                "current_version": current_plan_version,
                            },
                        )
                else:
                    await conn.execute(
                        "UPDATE travel_plans SET version = version + 1 WHERE id = $1;",
                        plan_id,
                    )

                update_query = """
                    UPDATE locations
                    SET name = COALESCE($1, name),
                        address = COALESCE($2, address),
                        latitude = COALESCE($3, latitude),
                        longitude = COALESCE($4, longitude),
                        arrival_date = COALESCE($5, arrival_date),
                        departure_date = COALESCE($6, departure_date),
                        budget = COALESCE($7, budget),
                        notes = COALESCE($8, notes),
                        visit_order = COALESCE($9, visit_order)
                    WHERE id = $10
                    RETURNING *;
                """
                row = await conn.fetchrow(
                    update_query,
                    location.name,
                    location.address,
                    location.latitude,
                    location.longitude,
                    location.arrival_date,
                    location.departure_date,
                    location.budget,
                    location.notes,
                    location.visit_order,
                    location_id,
                )
                return LocationResponse.model_validate(dict(row))

        except HTTPException:
            raise
        except (asyncpg.CheckViolationError, asyncpg.DataError, asyncpg.IntegrityConstraintViolationError) as e:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"error": f"Validation error: {e}"},
            )

    return await _run_on_shard(shard_key, _update)


@router.delete("/api/locations/{location_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_location(
    location_id: UUID,
    plan_version: Optional[int] = Query(None, description="Current parent plan version"),
):
    shard_key = get_shard_key(location_id)

    async def _delete(conn):
        async with conn.transaction():
            loc = await conn.fetchrow(
                "SELECT travel_plan_id FROM locations WHERE id = $1 FOR UPDATE;",
                location_id,
            )
            if not loc:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Location not found",
                )

            plan_id = loc["travel_plan_id"]

            if plan_version is not None:
                updated_plan = await conn.fetchrow(
                    "UPDATE travel_plans SET version = version + 1 WHERE id = $1 AND version = $2 RETURNING id;",
                    plan_id,
                    plan_version,
                )
                if not updated_plan:
                    current_plan_version = await conn.fetchval(
                        "SELECT version FROM travel_plans WHERE id = $1;",
                        plan_id,
                    )
                    if current_plan_version is None:
                        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Travel plan not found")
                    return JSONResponse(
                        status_code=status.HTTP_409_CONFLICT,
                        content={
                            "error": "Conflict: Parent travel plan has been modified",
                            "current_version": current_plan_version,
                        },
                    )
            else:
                await conn.execute("UPDATE travel_plans SET version = version + 1 WHERE id = $1;", plan_id)

            await conn.execute("DELETE FROM locations WHERE id = $1;", location_id)
            return None

    return await _run_on_shard(shard_key, _delete)
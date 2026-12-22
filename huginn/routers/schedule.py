"""Schedule endpoints — scheduled / recurring scraping jobs."""

import json
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError

from ..config import HuginnConfig
from ..errors import HuginnValueError
from ..masking import GivenAddresses, without_path
from ..models import ScheduleRequest, ScheduleResponse, SuccessResponse
from ..state import get_state
from ..tasks import check_scheduled_request
from ..web_address import own_words


def _response(schedule: dict) -> ScheduleResponse:
    """The schedule without the secrets in its addresses. The stored one keeps them, because each run needs them."""
    webhook, error = schedule["webhook_url"], schedule["last_error"]
    given = GivenAddresses.of_request(schedule["request"], webhook=webhook)
    return ScheduleResponse(
        **{name: value for name, value in schedule.items() if name not in ("request", "name", "webhook_url", "last_error")},
        name=given.hide_in_name(schedule["name"]),
        last_error=error and given.hide_in_log(error),
        webhook_url=webhook and without_path(webhook),
        request_json=json.dumps(given.hide_request(schedule["request"])),
        status="active" if schedule["enabled"] else "paused",
    )


def _check_request(job_type: str, request: dict, refuse_with: int) -> None:
    """Refuse a job that could not run now, and not each time the schedule is due."""
    try:
        check_scheduled_request(job_type, request)
    except ValidationError as e:
        problems = [f"request.{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors()]
        raise HTTPException(status_code=refuse_with, detail="; ".join(problems)) from e
    except HuginnValueError as e:
        raise HTTPException(status_code=refuse_with, detail=own_words(e)) from e


def create_schedule_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/schedule", response_model=ScheduleResponse, tags=["Schedule"])
    async def create_schedule(req: ScheduleRequest, auth=Depends(verify_api_key)):
        """Create a schedule. `job_type` is `sweep` (or `crawl`), `distill` or `flock`, and `request` is its body.

        With `enabled: false` it is stored paused, and resume starts it.
        """
        _check_request(req.job_type, req.request, refuse_with=422)
        try:
            schedule = await get_state().scheduler.add_schedule(**req.model_dump())
        except HuginnValueError as e:
            raise HTTPException(status_code=400, detail=own_words(e)) from e
        return _response(schedule)

    @router.get("/v1/schedule", response_model=List[ScheduleResponse], tags=["Schedule"])
    async def list_schedules(auth=Depends(verify_api_key)):
        """List all schedules."""
        return [_response(schedule) for schedule in await get_state().scheduler.list_schedules()]

    @router.get("/v1/schedule/{schedule_id}", response_model=ScheduleResponse, tags=["Schedule"])
    async def get_schedule(schedule_id: str, auth=Depends(verify_api_key)):
        """Get a specific schedule."""
        schedule = await get_state().scheduler.get_schedule(schedule_id)
        if not schedule:
            raise HTTPException(status_code=404, detail="Schedule not found")
        return _response(schedule)

    @router.delete("/v1/schedule/{schedule_id}", response_model=SuccessResponse, tags=["Schedule"])
    async def delete_schedule(schedule_id: str, auth=Depends(verify_api_key)):
        """Delete a schedule."""
        state = get_state()
        await state.scheduler.delete_schedule(schedule_id)
        return {"success": True}

    @router.post("/v1/schedule/{schedule_id}/pause", response_model=SuccessResponse, tags=["Schedule"])
    async def pause_schedule(schedule_id: str, auth=Depends(verify_api_key)):
        """Pause a schedule."""
        state = get_state()
        await state.scheduler.pause_schedule(schedule_id)
        return {"success": True}

    @router.post("/v1/schedule/{schedule_id}/resume", response_model=SuccessResponse, tags=["Schedule"])
    async def resume_schedule(schedule_id: str, auth=Depends(verify_api_key)):
        """Resume a schedule. One that can never run again is a 400 with the reason."""
        scheduler = get_state().scheduler
        if schedule := await scheduler.get_schedule(schedule_id):
            _check_request(schedule["job_type"], schedule["request"], refuse_with=400)
        try:
            await scheduler.resume_schedule(schedule_id)
        except HuginnValueError as e:
            raise HTTPException(status_code=400, detail=own_words(e)) from e
        return {"success": True}

    return router

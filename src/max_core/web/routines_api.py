"""Authenticated owner controls and background lifecycle for personal routines."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from max_core.routines import Routines, RoutineWorker


class RoutineBody(BaseModel):
    id: str | None = Field(default=None, max_length=100)
    kind: str = Field(max_length=20)
    title: str = Field(min_length=1, max_length=120)
    time: str = Field(max_length=5)
    days: list[int] = Field(min_length=1, max_length=7)
    enabled: bool
    instruction: str = Field(default="", max_length=2000)


class SettingsBody(BaseModel):
    paused: bool
    timezone: str = Field(max_length=100)
    quiet_start: str = Field(max_length=5)
    quiet_end: str = Field(max_length=5)


class GoalBody(BaseModel):
    id: str | None = Field(default=None, max_length=100)
    title: str = Field(min_length=1, max_length=200)
    progress: str = Field(default="", max_length=2000)
    state: str = "active"


def install(
    app: FastAPI,
    directory: Path,
    env: dict[str, str],
    require: Callable[[Request], str],
    session: Callable[[], Any],
) -> None:
    routines = Routines(directory, env)

    def generate(rule: dict[str, Any], now: dt.datetime) -> str:
        sess = session()
        if sess is None or not hasattr(sess, "routine_update"):
            raise RuntimeError("Assistant unavailable")
        return str(sess.routine_update(rule, now))

    worker = RoutineWorker(routines, generate)
    app.state.routine_worker = worker
    app.router.on_startup.append(worker.start)
    app.router.on_shutdown.append(worker.stop)

    def mutate(request: Request) -> None:
        require(request)
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "same_origin_required")

    @app.get("/routines")
    def page() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "routines.html")

    @app.get("/api/routines")
    def snapshot(request: Request) -> dict[str, Any]:
        require(request)
        return routines.snapshot()

    @app.put("/api/routines/settings")
    def settings(request: Request, body: SettingsBody) -> dict[str, bool]:
        mutate(request)
        try:
            routines.configure(body.model_dump())
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(422, "Invalid timezone or quiet hours") from None
        return {"saved": True}

    @app.post("/api/routines")
    def save(request: Request, body: RoutineBody) -> dict[str, str]:
        mutate(request)
        try:
            return {"id": routines.save_routine(body.model_dump())}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/routines/goals")
    def goal(request: Request, body: GoalBody) -> dict[str, str]:
        mutate(request)
        try:
            return {"id": routines.save_goal(body.title, body.progress, body.state, body.id)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/routines/updates/{key}/read")
    def read(request: Request, key: str) -> dict[str, bool]:
        mutate(request)
        routines.acknowledge(key)
        return {"saved": True}

    @app.delete("/api/routines/{collection}/{key}")
    def remove(request: Request, collection: str, key: str) -> dict[str, bool]:
        mutate(request)
        try:
            routines.remove(collection, key)
        except ValueError:
            raise HTTPException(404) from None
        return {"removed": True}

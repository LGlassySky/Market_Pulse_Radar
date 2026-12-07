"""Run the local Market Pulse Radar dashboard and background jobs."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
import sys
from threading import Thread
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
import httpx
import uvicorn

from notifiers import valid_webhook_token
from probe_sources import DEFAULT_DB
from radar_runtime import RadarService


STATIC_DIR = Path(__file__).with_name("static")


class NewsInput(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    url: str | None = Field(default=None, max_length=4096)
    body: str = Field(default="", max_length=25000)


class AnalyzeInput(BaseModel):
    event_id: int = Field(gt=0)
    symbol: str = Field(min_length=3, max_length=24)
    mode: Literal["auto", "rules", "llm"] = "auto"


class TrackInput(BaseModel):
    signal_id: int | None = Field(default=None, gt=0)


async def periodic(run, interval):
    while True:
        await asyncio.to_thread(run)
        await asyncio.sleep(interval)


def create_app(db=DEFAULT_DB, *, background=True):
    service = RadarService(Path(db))

    @asynccontextmanager
    async def lifespan(app):
        tasks = []
        if background:
            intervals = [
                (service.collect, "RADAR_COLLECT_INTERVAL", 90),
                (service.quote_job, "RADAR_QUOTES_INTERVAL", 45),
                (service.track, "RADAR_TRACK_INTERVAL", 300),
                (service.notify, "RADAR_NOTIFY_INTERVAL", 60),
            ]
            tasks = [asyncio.create_task(periodic(job, max(15, int(os.getenv(key, default)))))
                     for job, key, default in intervals]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
                       if not background else ["127.0.0.1", "localhost"])
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def restrict_origin(request, call_next):
        origin = request.headers.get("origin")
        if origin and request.method not in ("GET", "HEAD"):
            allowed = f'{request.url.scheme}://{request.headers.get("host")}'
            if origin != allowed:
                return JSONResponse({"detail": "Cross-origin writes are disabled."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/health")
    def health():
        return JSONResponse({"status": "ok"}, headers={"X-Market-Pulse-Radar": "1"})

    @app.get("/api/state")
    def state():
        return service.state()

    @app.get("/api/stream")
    async def stream(request: Request):
        async def events():
            previous = None
            ticks = 0
            while not await request.is_disconnected():
                payload = json.dumps(await asyncio.to_thread(service.state), ensure_ascii=True)
                if payload != previous:
                    yield f"event: state\ndata: {payload}\n\n"
                    previous, ticks = payload, 0
                elif ticks >= 6:
                    yield ": heartbeat\n\n"
                    ticks = 0
                await asyncio.sleep(2)
                ticks += 1

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/collect", status_code=202)
    def collect(tasks: BackgroundTasks):
        tasks.add_task(service.collect)
        tasks.add_task(service.quote_job)
        return {"scheduled": True}

    @app.post("/api/news", status_code=201)
    def news(payload: NewsInput):
        try:
            return service.add_news(payload, "manual")
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/api/webhook", status_code=201)
    def webhook(payload: NewsInput, authorization: str = Header(default="")):
        if not service.webhook_token:
            raise HTTPException(503, "Webhook is not configured.")
        if not authorization.startswith("Bearer ") or not valid_webhook_token(
            service.webhook_token, authorization.removeprefix("Bearer ")
        ):
            raise HTTPException(401, "Invalid webhook credentials.")
        try:
            return service.add_news(payload, "webhook")
        except ValueError as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/api/analyze")
    def analyze(payload: AnalyzeInput):
        try:
            return {"signal": service.analyze(payload.event_id, payload.symbol, payload.mode)}
        except (httpx.HTTPError, OSError) as error:
            raise HTTPException(503, "Market data is temporarily unavailable.") from error
        except (ValueError, RuntimeError) as error:
            raise HTTPException(400, str(error)) from error

    @app.post("/api/track")
    def track(payload: TrackInput | None = None):
        return {"results": service.track(payload.signal_id if payload else None)}

    return app


def main():
    load_dotenv(Path(__file__).with_name(".env"), override=False, interpolate=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=("serve",))
    parser.add_argument("--port", type=int, default=int(os.getenv("RADAR_PORT", "8766")))
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--no-background", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    application = create_app(args.db, background=not args.no_background)
    config = uvicorn.Config(application, host="127.0.0.1", port=args.port, timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    if args.managed and sys.stdin is not None:
        def stop_on_parent_exit():
            sys.stdin.buffer.read(1)
            server.should_exit = True

        Thread(target=stop_on_parent_exit, daemon=True).start()
    server.run()


if __name__ == "__main__":
    main()

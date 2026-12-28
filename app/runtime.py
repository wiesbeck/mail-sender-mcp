"""Serve the MCP application and replace it with new settings without a restart.

Restarting the container would disconnect a tunnel client that shares its network.
"""

import asyncio
import logging

from starlette.responses import JSONResponse

from container_config import ConfigurationError

logger = logging.getLogger("uvicorn.error")
_DRAIN_SECONDS = 180


class _Slot:
    """One MCP application with its lifespan, which must start and stop in the same task."""

    def __init__(self, app, settings):
        self.app = app
        self.settings = settings
        self.requests = 0
        self.idle = asyncio.Event()
        self.idle.set()
        self._stop = asyncio.Event()
        self._task = None

    async def start(self):
        ready = asyncio.get_running_loop().create_future()

        async def run():
            try:
                async with self.app.router.lifespan_context(self.app):
                    ready.set_result(None)
                    await self._stop.wait()
            except BaseException as exc:
                if ready.done():
                    raise
                ready.set_exception(exc)

        self._task = asyncio.create_task(run())
        await ready

    async def stop(self):
        self._stop.set()
        await asyncio.gather(self._task, return_exceptions=True)

    async def drain(self):
        try:
            await asyncio.wait_for(self.idle.wait(), _DRAIN_SECONDS)
        except TimeoutError:
            logger.warning("Stopping replaced settings while a request is still running.")
        await self.stop()


class Runtime:
    def __init__(self, store, build):
        self.store = store
        self.error = None
        self._build = build
        self._slot = None
        self._loop = None
        self._draining = {}
        self.on_drained = lambda: None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self._lifespan(receive, send)
        slot = self._slot
        if slot is None:
            # The process is healthy: the console is needed to repair the settings.
            if scope.get("path") == "/healthz":
                response = JSONResponse({"status": "configuration_error"})
            else:
                response = JSONResponse({"error": "Mail Sender is not configured"}, status_code=503)
            return await response(scope, receive, send)
        slot.requests += 1
        slot.idle.clear()
        try:
            await slot.app(scope, receive, send)
        finally:
            slot.requests -= 1
            if not slot.requests:
                slot.idle.set()

    async def _lifespan(self, receive, send):
        await receive()
        self._loop = asyncio.get_running_loop()
        try:
            await self._replace(self.store.load(), lambda: None)
        except ConfigurationError as exc:
            self.error = str(exc)
            logger.error("Mail Sender: %s Open the web console to fix it.", exc)
        await send({"type": "lifespan.startup.complete"})
        await receive()
        if self._slot is not None:
            await self._slot.stop()
        for task in self._draining:
            task.cancel()
        await send({"type": "lifespan.shutdown.complete"})

    async def _replace(self, settings, commit):
        slot = _Slot(self._build(settings), settings)
        await slot.start()
        try:
            commit()
        except BaseException:
            await slot.stop()
            raise
        old, self._slot, self.error = self._slot, slot, None
        if old is not None:
            task = asyncio.create_task(old.drain())
            self._draining[task] = old
            task.add_done_callback(self._drained)

    def _drained(self, task):
        self._draining.pop(task, None)
        if not task.cancelled():
            # The callback may wait for a change in progress, so it must not block this loop.
            self._loop.run_in_executor(None, self.on_drained)

    def settings_in_use(self):
        """Settings of the current application and of replaced ones that still serve requests."""
        slots = [self._slot, *list(self._draining.values())]
        return [slot.settings for slot in slots if slot is not None]

    def apply(self, settings, commit):
        """Start the new settings, commit them, then switch. Call from another thread."""
        if self._loop is None:
            raise ConfigurationError("The server is still starting.")
        asyncio.run_coroutine_threadsafe(self._replace(settings, commit), self._loop).result()

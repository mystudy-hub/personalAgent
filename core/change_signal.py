"""Wake local consumers after committed task changes."""

import asyncio


class ChangeSignal:
    def __init__(self):
        self.loop = None
        self.event = asyncio.Event()

    def bind(self):
        self.loop = asyncio.get_running_loop()
        self.event = asyncio.Event()

    def notify(self):
        loop = self.loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._publish)

    def _publish(self):
        self.event.set()
        self.event = asyncio.Event()

    async def wait(self, event, timeout):
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except TimeoutError:
            return False
        return True

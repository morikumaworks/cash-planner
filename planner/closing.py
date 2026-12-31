"""End the application some seconds after the last window was closed.

All windows of a browser share one open connection (static/alive_worker.js), so nothing depends on timers that a
browser slows down in the background, and any number of windows takes only one connection. When the connection is
gone, it depends on what the pages last said. In doubt the application goes on: that only means that it stays there.
"""

import asyncio
import json
from secrets import token_hex

CALM = 15  # Seconds without any window. A page that is loaded again or changed is back long before.
ASKED = 60  # Seconds after another click on the shortcut: its window is on the way.
RECENT = 5  # Seconds within which things count as having happened together.
FORGET = 12 * 60 * 60  # Seconds after which such a page is given up.
PATH = "/alive"


class Watch:
    def __init__(self, stop, hosts):
        self.stop, self.hosts = stop, hosts
        self.id = token_hex(8)
        self.connections = self.requests = self.now = 0
        self.left = CALM
        self.pages = {}  # id: (number of the message, state, when)
        self.over = asyncio.Event()
        self.clock = None

    def end(self):
        self.over.set()  # The open connections would hold up the end of the server.
        self.stop()

    def tick(self):
        """Called every second. Seconds are counted here, so a PC that slept does not make them pass at once."""
        self.now += 1
        asleep = any(state in ("hidden", "asleep") and self.now - since < FORGET for _, state, since in self.pages.values())
        if self.connections or self.requests or asleep:
            self.left = max(self.left - 1, CALM)
            return
        self.left -= 1
        if self.left <= 0:
            self.end()

    async def run(self):
        while not self.over.is_set():
            await asyncio.sleep(1)
            self.tick()

    def say(self, body):
        message = json.loads(body)
        page, number, state = message["page"], message["number"], message["state"]
        if state == "asleep":  # From the worker: gone without a word, while the browser goes on.
            if self.pages.get(page, (0, ""))[1] == "hidden":
                self.pages[page] = self.pages[page][0], state, self.now
            return
        if (type(page) is not str or len(page) > 40 or type(number) is not int
                or state not in ("shown", "hidden", "closed")):
            raise ValueError
        # The messages of a page that closes can arrive in any order.
        if number > self.pages.get(page, (0,))[0]:
            self.pages[page] = number, state, self.now

    def dropped(self):
        """The last window is gone. A browser that is closed as a whole says so only for the tabs in front.

        If only hidden pages vanished, the browser may have put them to sleep to save memory, so they still count.
        """
        if any(state == "shown" or state != "asleep" and self.now - since < RECENT
               for _, state, since in self.pages.values()):
            for page, (number, state, _) in list(self.pages.items()):
                if state in ("shown", "hidden"):
                    self.pages[page] = number, "closed", self.now

    async def connected(self, receive, send):
        if self.clock is None:
            self.clock = asyncio.create_task(self.run())
        self.connections += 1
        try:
            await answer(send, 200, b"text/event-stream", f"retry: 1000\ndata: {self.id}\n\n".encode(), more=True)
            gone = asyncio.ensure_future(closed(receive))
            over = asyncio.ensure_future(self.over.wait())
            await asyncio.wait((gone, over), return_when=asyncio.FIRST_COMPLETED)
            gone.cancel()
            over.cancel()
            if self.over.is_set():
                await send({"type": "http.response.body", "body": b""})
        finally:
            self.connections -= 1
            if not self.connections:
                self.dropped()

    def around(self, app):
        async def watched(scope, receive, send):
            if scope["type"] != "http":
                return await app(scope, receive, send)
            path = scope["path"]
            if path.startswith("/instance/"):
                if self.over.is_set():
                    return await answer(send, 503)  # The one who asks waits for the port and starts anew.
                self.left = ASKED
            if path != PATH:
                self.requests += 1
                try:
                    return await app(scope, receive, send)
                finally:
                    self.requests -= 1
            headers = [(name, value.decode("latin-1")) for name, value in scope["headers"]]
            host = [value for name, value in headers if name == b"host"]
            origin = [value for name, value in headers if name == b"origin"]
            site = [value for name, value in headers if name == b"sec-fetch-site"]
            if (len(host) != 1 or host[0] not in self.hosts or origin not in ([], ["http://" + host[0]])
                    or site not in ([], ["same-origin"])):
                return await answer(send, 403)
            if scope["method"] == "GET":
                return await self.connected(receive, send)
            if scope["method"] != "POST" or not origin:
                return await answer(send, 405)
            try:
                self.say(await short_body(receive))
            except (ValueError, KeyError, TypeError):
                return await answer(send, 422)
            await answer(send, 204)
        return watched


async def closed(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


async def short_body(receive):
    body = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            raise ValueError
        body += message.get("body", b"")
        if len(body) > 500:
            raise ValueError
        if not message.get("more_body"):
            return body


async def answer(send, status, kind=b"text/plain", body=b"", more=False):
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", kind), (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")]})
    await send({"type": "http.response.body", "body": body, "more_body": more})

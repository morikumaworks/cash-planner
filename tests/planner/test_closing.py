"""The application ends after the last window was closed, and in doubt it goes on."""

import asyncio
import json
import unittest

from planner import closing

HOST = "127.0.0.1:8895"


class ClosingTests(unittest.TestCase):
    def setUp(self):
        self.ended = 0
        self.watch = closing.Watch(self.end, {HOST})

    def end(self):
        self.ended += 1

    def say(self, page, number, state):
        self.watch.say(json.dumps({"page": page, "number": number, "state": state}))

    def pass_seconds(self, seconds):
        """Return the second in which the application ended, or None."""
        for second in range(1, seconds + 1):
            self.watch.tick()
            if self.ended:
                return second

    def open(self, *pages):
        self.watch.connections = 1
        for page in pages:
            self.say(page, 1, "shown")

    def drop(self):
        self.watch.connections = 0
        self.watch.dropped()

    def test_the_last_window_ends_it_after_a_while(self):
        self.open("a")
        self.assertIsNone(self.pass_seconds(100_000))
        self.say("a", 2, "closed")
        self.drop()
        self.assertEqual(self.pass_seconds(100), closing.CALM)

    def test_a_page_loaded_again_starts_the_count_anew(self):
        self.open("a")
        for number in range(20):
            self.drop()
            self.assertIsNone(self.pass_seconds(closing.CALM - 1))
            self.open(f"b{number}")
            self.assertIsNone(self.pass_seconds(1))

    def test_a_crash_or_a_closed_browser_needs_no_word(self):
        self.open("front", "tab")
        self.say("tab", 2, "hidden")
        self.pass_seconds(1000)
        self.drop()
        self.assertEqual(self.pass_seconds(100), closing.CALM)

    def test_pages_put_to_sleep_still_count(self):
        self.open("tab", "other")
        self.say("tab", 2, "hidden")
        self.pass_seconds(1000)
        self.say("tab", 0, "asleep")
        self.say("other", 2, "closed")
        self.drop()
        self.assertGreater(self.pass_seconds(closing.FORGET + 100), closing.FORGET - 2000)

    def test_only_hidden_pages_that_vanish_leave_a_doubt(self):
        self.open("tab")
        self.say("tab", 2, "hidden")
        self.pass_seconds(1000)
        self.drop()
        self.assertIsNone(self.pass_seconds(1000))
        # The next window that is closed settles it.
        self.open("b")
        self.say("b", 2, "closed")
        self.drop()
        self.assertEqual(self.pass_seconds(100), closing.CALM)

    def test_messages_in_any_order(self):
        self.open("a")
        self.say("a", 3, "closed")
        self.say("a", 2, "hidden")
        self.say("a", 0, "asleep")
        self.drop()
        self.assertEqual(self.pass_seconds(100), closing.CALM)

    def test_work_is_waited_for(self):
        self.open("a")
        self.drop()
        self.watch.requests = 1
        self.assertIsNone(self.pass_seconds(10_000))
        self.watch.requests = 0
        self.assertEqual(self.pass_seconds(100), closing.CALM)

    def request(self, method, path=closing.PATH, body=b"", host=HOST, origin="http://" + HOST, site=None):
        sent = []

        async def receive():
            return {"type": "http.request", "body": body}

        async def send(message):
            sent.append(message)

        async def app(scope, receive, send):
            self.assertEqual(self.watch.requests, 1)
            await closing.answer(send, 200)

        headers = [(b"host", host.encode())] + ([(b"origin", origin.encode())] if origin else []) + (
            [(b"sec-fetch-site", site)] if site else [])
        asyncio.run(self.watch.around(app)({"type": "http", "method": method, "path": path, "headers": headers},
                                           receive, send))
        self.assertEqual(self.watch.requests, 0)
        return sent[0]["status"]

    def test_another_start_gets_time_or_is_sent_away(self):
        self.open("a")
        self.drop()
        self.pass_seconds(closing.CALM - 1)
        self.assertEqual(self.request("GET", "/instance/abc"), 200)
        self.assertEqual(self.pass_seconds(1000), closing.ASKED)
        self.assertEqual(self.request("GET", "/instance/abc"), 503)

    def test_only_its_own_pages_are_heard(self):
        good = json.dumps({"page": "a", "number": 1, "state": "shown"}).encode()
        self.assertEqual(self.request("POST", body=good), 204)
        self.assertEqual(list(self.watch.pages), ["a"])
        other = good.replace(b'"a"', b'"b"')
        self.assertEqual(self.request("POST", body=other, origin="http://example.com"), 403)
        self.assertEqual(self.request("POST", body=other, origin=None), 405)
        self.assertEqual(self.request("GET", host="example.com"), 403)
        self.assertEqual(self.request("GET", origin=None, site=b"cross-site"), 403)
        self.assertEqual(self.request("GET", origin="http://example.com"), 403)
        for body in (b"", b"{", b"[]", b"1", b'{"page":"b"}', other.replace(b"shown", b"gone"),
                     other.replace(b"1", b'"1"'), other + b" " * 600):
            with self.subTest(body[:40]):
                self.assertEqual(self.request("POST", body=body), 422)
        self.assertEqual(list(self.watch.pages), ["a"])


if __name__ == "__main__":
    unittest.main()

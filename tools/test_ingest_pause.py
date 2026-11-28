"""Offline tests for common/ingest_pause.py and its use in aqd_api.AQD.call (script_google_map#33, web an_uong_quanh_day#1651).

Contract: while the server's `ingest_paused` switch is on, every write answers 503 + Retry-After + {"error":"ingest_paused",
"retry_after":300}. The crawler sleeps Retry-After (default 300, cap 900) and retries the SAME item; the item is never failed.
No network and no real sleeping: the HTTP session, the clock and sleep are fakes.

Run: python3 tools/test_ingest_pause.py   (the aqd_api checks need `requests` + Pillow)
"""
import json, os, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "common"))
import ingest_pause  # noqa: E402

try:
    import requests  # noqa: F401
    import PIL  # noqa: F401
    HAVE_REQUESTS = True
except ImportError:
    HAVE_REQUESTS = False

PAUSED_BODY = {"error": "ingest_paused", "retry_after": 300}


class PauseTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.clock = [5000.0]
        self.slept = []
        self.logs = []

        def sleep(sec):
            self.slept.append(sec)
            self.clock[0] += sec

        self.make = lambda **kw: ingest_pause.Pause(os.path.join(self.dir, "ingest_pause.json"), sleep=sleep,
                                                    now=lambda: self.clock[0], log=self.logs.append, **kw)

    def test_retry_after_defaults_to_300_and_is_capped_at_900(self):
        f = ingest_pause.retry_after
        self.assertEqual(300, f({}, None))
        self.assertEqual(300, f({"Retry-After": "soon"}, {}))
        self.assertEqual(120, f({"Retry-After": "120"}, {}))
        self.assertEqual(900, f({"Retry-After": "5000"}, {}))
        self.assertEqual(77, f({}, {"retry_after": 77}))
        self.assertEqual(300, f({"Retry-After": "0"}, {"retry_after": -4}))

    def test_only_a_503_with_error_ingest_paused_is_a_pause(self):
        self.assertTrue(ingest_pause.is_paused_response(503, PAUSED_BODY))
        self.assertFalse(ingest_pause.is_paused_response(503, {"error": {"code": "overloaded"}}))
        self.assertFalse(ingest_pause.is_paused_response(503, None))
        self.assertFalse(ingest_pause.is_paused_response(500, PAUSED_BODY))

    def test_wait_sleeps_until_the_pause_ends_and_logs_enter_and_leave_once(self):
        pause = self.make()
        pause.enter(300)
        pause.enter(300)
        pause.wait()
        pause.wait()
        self.assertGreaterEqual(sum(self.slept), 300)
        self.assertLessEqual(sum(self.slept), 310)
        self.assertEqual(1, len([m for m in self.logs if "paused" in m and "resum" not in m]))
        self.assertEqual(1, len([m for m in self.logs if "resum" in m]))
        self.assertFalse(pause.active())

    def test_the_pause_is_shared_through_the_state_file(self):
        self.make().enter(300)
        other = self.make()
        self.assertTrue(other.active())
        other.clear()
        self.assertFalse(self.make().active())

    def test_a_stop_all_during_the_pause_ends_the_wait_with_an_error(self):
        pause = self.make(stop_check=lambda: True)
        pause.enter(300)
        with self.assertRaises(ingest_pause.PauseStopped):
            pause.wait()

    def test_enter_caps_the_duration(self):
        pause = self.make()
        pause.enter(99999)
        pause.wait()
        self.assertLessEqual(sum(self.slept), 910)

    def test_default_pause_lives_in_the_session_dir_and_stops_on_stop_all(self):
        root = os.path.join(self.dir, "root")
        os.makedirs(root)
        with mock.patch.dict(os.environ, {"AQD_ROOT": root, "AQD_SESSION_DIR": os.path.join(root, "sess")}):
            pause = ingest_pause.default_pause()
            self.assertEqual(os.path.join(root, "sess", "ingest_pause.json"), pause.path)
            pause.enter(300)
            self.assertTrue(os.path.exists(pause.path))
            open(os.path.join(root, "STOP_ALL"), "w").close()
            with self.assertRaises(ingest_pause.PauseStopped):
                pause.wait()
            pause.clear()


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers, self.reason = status, body, headers or {}, "x"

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r


@unittest.skipUnless(HAVE_REQUESTS, "needs requests + Pillow (pip install -r requirements.txt)")
class CallTest(unittest.TestCase):
    def setUp(self):
        import aqd_api
        self.api = aqd_api
        self.dir = tempfile.mkdtemp()
        self.clock = [9000.0]
        self.slept = []

        def sleep(sec):
            self.slept.append(sec)
            self.clock[0] += sec

        self.pause = ingest_pause.Pause(os.path.join(self.dir, "p.json"), sleep=sleep, now=lambda: self.clock[0],
                                        log=lambda m: None)
        for p in (mock.patch.object(aqd_api, "PAUSE", self.pause),
                  mock.patch.object(aqd_api.time, "sleep", side_effect=sleep),
                  mock.patch.object(aqd_api, "THROTTLE", 0)):
            p.start()
            self.addCleanup(p.stop)
        self.client = aqd_api.AQD(base="https://aqd.test")
        self.client.tokens.access = lambda force=False: "tok"

    def use(self, *responses):
        self.session = FakeSession(*responses)
        self.client._tl.s = self.session

    def paused(self, headers=None):
        return FakeResponse(503, dict(PAUSED_BODY), headers or {"Retry-After": "300"})

    def test_a_write_that_gets_ingest_paused_sleeps_retry_after_and_retries_the_same_request(self):
        self.use(self.paused(), self.paused(), FakeResponse(200, {"restaurant": {"id": 7}}))
        out = self.client.call("PATCH", "/v1/admin/restaurants/7", json_body={"name": "x"})
        self.assertEqual({"restaurant": {"id": 7}}, out)
        self.assertEqual(3, len(self.session.calls))
        self.assertEqual(1, len({json.dumps(c[2]["json"]) for c in self.session.calls}))
        self.assertGreaterEqual(sum(self.slept), 600)

    def test_it_does_not_use_up_the_retry_budget_even_with_no_retries(self):
        self.use(self.paused(), self.paused(), self.paused(), FakeResponse(201, {"photo": {"id": 3}}))
        out = self.client.call("POST", "/v1/admin/restaurants/7/photos", json_body={"image_urls": ["u"]}, raw_status=(422,),
                               retries=0, retry_status=(), retry_network=False)
        self.assertEqual({"photo": {"id": 3}}, out)
        self.assertEqual(4, len(self.session.calls))

    def test_a_photo_upload_is_retried_after_the_pause(self):
        self.use(self.paused(), FakeResponse(201, {"photo": {"id": 9}}))
        self.assertEqual(9, self.client.upload_bytes(7, b"jpgbytes"))
        self.assertEqual(2, len(self.session.calls))

    def test_retry_after_is_capped_and_defaults(self):
        self.use(self.paused({"Retry-After": "5000"}), FakeResponse(503, dict(PAUSED_BODY), {}), FakeResponse(200, {}))
        self.client.call("PUT", "/v1/admin/restaurants/7/menu", json_body={"rows": []})
        self.assertLessEqual(max(self.slept), 910)
        self.assertGreaterEqual(sum(self.slept), 900 + 300)

    def test_a_stored_pause_makes_the_next_write_wait_before_it_is_sent_but_not_a_get(self):
        self.pause.enter(300)
        self.use(FakeResponse(200, {"photos": []}))
        self.client.call("GET", "/v1/admin/restaurants/7/photos")
        self.assertEqual([], self.slept)
        self.client.call("PATCH", "/v1/admin/restaurants/7", json_body={"name": "x"})
        self.assertGreaterEqual(sum(self.slept), 300)

    def test_other_503_keeps_the_old_behaviour(self):
        self.use(FakeResponse(503, {"error": {"code": "overloaded"}}, {"Retry-After": "7"}), FakeResponse(200, {"ok": 1}))
        self.assertEqual({"ok": 1}, self.client.call("GET", "/v1/admin/restaurants"))
        self.assertEqual([7.0], self.slept)
        self.use(FakeResponse(500, {"error": {"code": "boom"}}))
        with self.assertRaises(self.api.APIError) as raised:
            self.client.call("PATCH", "/v1/admin/restaurants/7", json_body={}, retries=0)
        self.assertEqual(500, raised.exception.status)
        self.use(FakeResponse(503, {"error": {"code": "overloaded"}}))
        with self.assertRaises(self.api.APIError) as raised:
            self.client.call("PATCH", "/v1/admin/restaurants/7", json_body={}, retries=0, retry_status=())
        self.assertEqual(503, raised.exception.status)


if __name__ == "__main__":
    unittest.main()

import os
import sys
import tempfile
import types
import unittest
from email.message import Message
from types import SimpleNamespace
from unittest.mock import patch


def install_image_stubs():
    pil = types.ModuleType("PIL")
    image = types.ModuleType("PIL.Image")
    image.Resampling = SimpleNamespace(LANCZOS=1)
    pil.Image = image
    sys.modules["PIL"] = pil
    sys.modules["PIL.Image"] = image
    for name in ("ImageDraw", "ImageFilter", "ImageFont", "ImageOps", "ImageStat"):
        module = types.ModuleType("PIL." + name)
        if name == "ImageFilter":
            module.Kernel = lambda *args, **kwargs: None
        setattr(pil, name, module)
        sys.modules["PIL." + name] = module


install_image_stubs()
import memory


class FakeImmich:
    def __init__(self, assets):
        self.assets = assets
        self.visibility = "timeline"

    def search(self, person_ids, kind, after, before, cap, **kwargs):
        return self.assets.get(kind, [])[:cap]


class LocationTests(unittest.TestCase):
    def test_location_values_normalizes_json_and_deduplicates_case_insensitively(self):
        self.assertEqual(memory.location_values('["Boston"," boston ","Salem"]'),
                         ["Boston", "Salem"])

    def test_search_plan_keeps_city_and_state_multi_select_semantics(self):
        cfg = SimpleNamespace(cities=["Boston", "Salem"], states=["MA"])
        self.assertEqual(memory.location_search_plan(cfg), [(None, "MA")])
        cfg.states = []
        self.assertEqual(memory.location_search_plan(cfg), [("Boston", None), ("Salem", None)])
        cfg.cities = []
        cfg.states = ["MA"]
        self.assertEqual(memory.location_search_plan(cfg), [(None, "MA")])

    def test_location_match_requires_both_selected_dimensions(self):
        asset = {"exifInfo": {"city": "Boston", "state": "MA"}}
        self.assertTrue(memory.location_matches(asset, {"boston"}, {"ma"}))
        self.assertFalse(memory.location_matches(asset, {"boston"}, {"nh"}))

    def test_location_options_return_counts_and_city_state_context(self):
        assets = {
            "IMAGE": [
                {"id": "a001", "exifInfo": {"city": "Boston", "state": "MA"}},
                {"id": "a002", "exifInfo": {"city": "Boston", "state": "MA"}},
                {"id": "a003", "exifInfo": {"city": "Portland", "state": "ME"}},
            ],
            "VIDEO": [
                {"id": "v001", "exifInfo": {"city": "Boston", "state": "MA"}},
            ],
        }
        cfg = SimpleNamespace(include_archived=False, max_candidates=100,
                              memory_mode="range", year="", date_from="", date_to="", last_days=0)
        result = memory.location_options(cfg, FakeImmich(assets))
        self.assertEqual(result["cities"][0], {"name": "Boston", "states": ["MA"], "count": 3})
        self.assertEqual(result["states"], [{"name": "MA", "count": 3}, {"name": "ME", "count": 1}])
        self.assertFalse(result["limited"])

    def test_location_options_warn_at_candidate_cap(self):
        cfg = SimpleNamespace(include_archived=False, max_candidates=1,
                              memory_mode="range", year="", date_from="", date_to="", last_days=0)
        result = memory.location_options(
            cfg, FakeImmich({"IMAGE": [{"id": "a001", "exifInfo": {"city": "Boston"}}]})
        )
        self.assertTrue(result["limited"])


class RequestOriginTests(unittest.TestCase):
    def handler(self, host, origin, public_url="", fetch_site="same-origin"):
        handler = memory.Web.__new__(memory.Web)
        handler.headers = Message()
        handler.headers["Host"] = host
        if origin is not None:
            handler.headers["Origin"] = origin
        if fetch_site:
            handler.headers["Sec-Fetch-Site"] = fetch_site
        handler.cfg = SimpleNamespace(web_password="secret", public_url=public_url)
        return handler

    def test_same_origin_requires_matching_scheme_host_and_port(self):
        self.assertTrue(self.handler("mem.local:8099", "http://mem.local:8099").same_site())
        self.assertFalse(self.handler("mem.local:8099", "http://mem.local:8100").same_site())
        self.assertFalse(self.handler("mem.local:8099", None).same_site())

    def test_public_https_origin_is_allowed_and_cross_site_fetch_is_rejected(self):
        self.assertTrue(self.handler("proxy.local:8099", "https://mem.example",
                                     "https://mem.example").same_site())
        self.assertFalse(self.handler("mem.local:8099", "http://mem.local:8099",
                                      fetch_site="cross-site").same_site())


class JobTests(unittest.TestCase):
    def test_ffmpeg_does_not_start_after_cancellation(self):
        memory.JOB_CANCEL.set()
        try:
            with patch("memory.subprocess.Popen") as popen:
                with self.assertRaises(memory.JobCancelled):
                    memory.ff(SimpleNamespace(threads=1), [])
                popen.assert_not_called()
        finally:
            memory.JOB_CANCEL.clear()

    def test_running_job_is_reported_as_interrupted_after_restart(self):
        saved = {key: memory.JOB[key] for key in
                 ("status_path", "running", "status", "stage", "started", "result", "last_persist")}
        try:
            with tempfile.TemporaryDirectory() as directory:
                memory.JOB.update(status_path=directory + "/job-status.json", running=True,
                                  status="running", stage="Rendering clip 4", started=123,
                                  result=None, last_persist=0)
                self.assertEqual(memory.persist_job_status(force=True), "")
                self.assertEqual(os.stat(memory.JOB["status_path"]).st_mode & 0o777, 0o600)
                memory.JOB["running"] = False
                memory.initialize_job_status(SimpleNamespace(data_dir=directory))
                self.assertEqual(memory.JOB["status"], "interrupted")
                self.assertIn("Rendering clip 4", memory.JOB["stage"])
                self.assertTrue(memory.JOB["result"]["interrupted"])
        finally:
            memory.JOB.update(saved)


if __name__ == "__main__":
    unittest.main()

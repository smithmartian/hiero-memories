import os
import sys
import tempfile
import types
import unittest
from datetime import datetime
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


class ClipCaptionTests(unittest.TestCase):
    def test_clip_captions_trim_and_omit_blank_values(self):
        captions = memory.validate_clip_captions(
            {"a001": "  Summer trip  ", "v001": "   "}, ["a001", "v001"]
        )
        self.assertEqual(captions, {"a001": "Summer trip"})

    def test_clip_captions_reject_unknown_ids_and_oversized_text(self):
        with self.assertRaises(memory.UserError):
            memory.validate_clip_captions({"x001": "Caption"}, ["a001"])
        with self.assertRaises(memory.UserError):
            memory.validate_clip_captions({"a001": "x" * 101}, ["a001"])

    def test_render_uses_custom_captions_for_photos_and_videos(self):
        class Api:
            def download_video(self, asset_id, path, max_mb):
                with open(path, "wb") as output:
                    output.write(b"video")
                return True

        def make_canvas(source, destination, cfg, box=None):
            with open(destination, "wb") as output:
                output.write(b"canvas")

        def write_movie(cfg, args):
            with open(args[-1], "wb") as output:
                output.write(b"movie")

        with tempfile.TemporaryDirectory() as directory:
            cfg = SimpleNamespace(photo_quality="preview", width=1280, name_labels="off", title_seconds=0,
                                 memory_mode="range", cities=[], states=[], output_dir=directory,
                                 chapter_seconds=2.5, photo_seconds=3.5, video_seconds=5, max_video_mb=300,
                                 music_file="none", face_aware=False)
            clips = [
                SimpleNamespace(id="a001", kind="IMAGE", t=datetime(2024, 1, 1), preview_path="preview",
                                box=None, place=None),
                SimpleNamespace(id="v001", kind="VIDEO", t=datetime(2024, 2, 1), duration=5, place=None),
            ]
            shown = []
            with patch.object(memory, "make_caption", side_effect=lambda cfg, text, path: shown.append(text)), \
                    patch.object(memory, "make_canvas", side_effect=make_canvas), \
                    patch.object(memory, "render_still"), patch.object(memory, "render_clip"), \
                    patch.object(memory, "probe_duration", return_value=5), \
                    patch.object(memory, "pick_music", return_value=None), \
                    patch.object(memory, "ff", side_effect=write_movie):
                memory.render_all(cfg, Api(), clips, [], memory.random.Random(1), directory,
                                  {0: "Automatic photo", 1: "Automatic video"}, [],
                                  {"a001": "Custom photo", "v001": "Custom video"})
            self.assertEqual(shown, ["Custom photo", "Custom video"])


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

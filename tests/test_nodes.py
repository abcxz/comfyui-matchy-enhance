import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import nodes  # noqa: E402

VALID_CLIP_ID = "enh_" + "a1b2c3d4e5" * 2
FAKE_MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 128
FAKE_WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 128


class _FakeResp(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(body)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class MatchyEnhanceNodesTests(unittest.TestCase):
    def test_no_base_url_widget_on_either_node(self):
        for cls in (nodes.MatchyEnhanceVideoFileNode, nodes.MatchyEnhanceImagesNode):
            inputs = cls.INPUT_TYPES()
            all_keys = set(inputs.get("required", {})) | set(inputs.get("optional", {}))
            self.assertNotIn("base_url", all_keys)

    def test_resolve_base_url_rejects_unsafe_values(self):
        bad_urls = [
            "http://studio.matchylabs.xyz",
            "https://user:pass@studio.matchylabs.xyz",
            "https://studio.matchylabs.xyz?foo=1",
            "https://studio.matchylabs.xyz#frag",
            "https://studio.matchylabs.xyz;param=1",
            "https:///missing-host",
        ]
        for bad in bad_urls:
            with self.subTest(url=bad):
                with mock.patch.dict(os.environ, {"MATCHY_BASE_URL": bad}, clear=False):
                    with self.assertRaises(ValueError):
                        nodes._resolve_base_url()

    def test_validate_download_url_allows_official_and_relative(self):
        root, host, port = ("https://studio.matchylabs.xyz", "studio.matchylabs.xyz", None)
        self.assertEqual(
            nodes._validate_download_url("/api/enhance/file/x.clean?exp=9&sig=a", root, host, port),
            "https://studio.matchylabs.xyz/api/enhance/file/x.clean?exp=9&sig=a",
        )
        self.assertEqual(
            nodes._validate_download_url("https://cdn.matchylabs.xyz/out.mp4", root, host, port),
            "https://cdn.matchylabs.xyz/out.mp4",
        )

    def test_validate_download_url_blocks_bad_hosts_and_schemes(self):
        root, host, port = ("https://studio.matchylabs.xyz", "studio.matchylabs.xyz", None)
        bad_urls = [
            "//evil.example/file.mp4",
            "http://studio.matchylabs.xyz/file.mp4",
            "file:///etc/passwd",
            "https://evil.example/file.mp4",
            "https://studio.matchylabs.xyz:8443/file.mp4",
            "https://user@studio.matchylabs.xyz/file.mp4",
            "https://matchylabs.xyz.evil.example/file.mp4",
            "https://studio.matchylabs.xyz/file.mp4\nX-Inject: 1",
        ]
        for bad in bad_urls:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    nodes._validate_download_url(bad, root, host, port)

    def test_custom_base_url_pins_host_and_port(self):
        with mock.patch.dict(os.environ, {"MATCHY_BASE_URL": "https://gw.internal.test:8443/proxy/"}, clear=False):
            root, host, port = nodes._resolve_base_url()
            self.assertEqual(root, "https://gw.internal.test:8443/proxy")
            self.assertEqual(
                nodes._validate_download_url("https://gw.internal.test:8443/file.mp4", root, host, port),
                "https://gw.internal.test:8443/file.mp4",
            )
            with self.assertRaises(ValueError):
                nodes._validate_download_url("https://studio.matchylabs.xyz/file.mp4", root, host, port)
            with self.assertRaises(ValueError):
                nodes._validate_download_url("https://gw.internal.test/file.mp4", root, host, port)

    def test_redirect_handler_strips_auth_and_blocks_evil_host(self):
        handler = nodes._SafeHTTPSRedirectHandler(
            "https://studio.matchylabs.xyz", "studio.matchylabs.xyz", None
        )
        req = urllib.request.Request(
            "https://studio.matchylabs.xyz/api/enhance/clips",
            headers={"Authorization": "Bearer secret"},
        )
        redir = handler.redirect_request(
            req, None, 302, "Found", {}, "/api/enhance/file/out.mp4"
        )
        self.assertEqual(redir.full_url, "https://studio.matchylabs.xyz/api/enhance/file/out.mp4")
        self.assertNotIn("Authorization", redir.headers)
        self.assertNotIn("Authorization", redir.unredirected_hdrs)
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")

    def test_opener_blocks_non_https_schemes(self):
        opener = nodes._build_https_opener(
            "https://studio.matchylabs.xyz", "studio.matchylabs.xyz", None
        )
        for bad in ("file:///etc/passwd", "http://studio.matchylabs.xyz/", "ftp://example.com/a"):
            with self.subTest(url=bad):
                with self.assertRaises(urllib.error.URLError):
                    opener.open(bad)

    def test_validate_clip_id(self):
        self.assertEqual(nodes._validate_clip_id(VALID_CLIP_ID), VALID_CLIP_ID)
        for bad in ("../evil", "enh_short", "enh_" + "Z" * 20, "job_1234", "", None):
            with self.subTest(clip_id=bad):
                with self.assertRaises(ValueError):
                    nodes._validate_clip_id(bad)

    def test_validate_input_video_path_enforces_dir_ext_and_magic(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = os.path.join(tmp, "input")
            other_dir = os.path.join(tmp, "outside")
            os.makedirs(in_dir)
            os.makedirs(other_dir)
            good_mp4 = os.path.join(in_dir, "clip.mp4")
            good_webm = os.path.join(in_dir, "clip.webm")
            bad_magic = os.path.join(in_dir, "fake.mp4")
            bad_ext = os.path.join(in_dir, "note.txt")
            outside_mp4 = os.path.join(other_dir, "ext.mp4")
            for p, data in (
                (good_mp4, FAKE_MP4),
                (good_webm, FAKE_WEBM),
                (bad_magic, b"not a real video file at all"),
                (bad_ext, FAKE_MP4),
                (outside_mp4, FAKE_MP4),
            ):
                with open(p, "wb") as fh:
                    fh.write(data)

            with mock.patch.object(nodes, "_get_allowed_input_dirs", return_value=[os.path.realpath(in_dir)]):
                self.assertEqual(nodes._validate_input_video_path(good_mp4), os.path.realpath(good_mp4))
                self.assertEqual(nodes._validate_input_video_path(good_webm), os.path.realpath(good_webm))
                with self.assertRaises(ValueError):
                    nodes._validate_input_video_path(bad_magic)
                with self.assertRaises(ValueError):
                    nodes._validate_input_video_path(bad_ext)
                with self.assertRaises(ValueError):
                    nodes._validate_input_video_path(outside_mp4)
                # Explicit allow_temp_file permits internal temp encode
                self.assertEqual(
                    nodes._validate_input_video_path(outside_mp4, allow_temp_file=outside_mp4),
                    os.path.realpath(outside_mp4),
                )
                # Operator override permits external paths
                with mock.patch.dict(os.environ, {"MATCHY_ALLOW_EXTERNAL_INPUT": "1"}, clear=False):
                    self.assertEqual(nodes._validate_input_video_path(outside_mp4), os.path.realpath(outside_mp4))

    def test_safe_output_path_rejects_symlink_and_sanitizes_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "output")
            os.makedirs(out_dir)
            target = nodes._safe_output_path(out_dir, VALID_CLIP_ID, "../../weird/prefix!")
            self.assertEqual(os.path.dirname(target), os.path.realpath(out_dir))
            self.assertTrue(os.path.basename(target).endswith(f"_{VALID_CLIP_ID}.mp4"))
            self.assertNotIn("..", os.path.basename(target))

            link_path = nodes._safe_output_path(out_dir, VALID_CLIP_ID, "clean")
            os.symlink("/etc/passwd", link_path)
            with self.assertRaises(ValueError):
                nodes._safe_output_path(out_dir, VALID_CLIP_ID, "clean")

    def test_download_enforces_size_limit_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            class _BigOpener:
                def open(self, req, timeout=180):
                    return _FakeResp(b"x" * 1024, headers={"Content-Length": "1024"})

            with mock.patch.object(nodes, "MAX_DOWNLOAD_BYTES", 256):
                with self.assertRaises(ValueError):
                    nodes._download_to_output(_BigOpener(), "https://studio.matchylabs.xyz/a.mp4", tmp, VALID_CLIP_ID)
            self.assertEqual(os.listdir(tmp), [])

    def test_pick_video_path_from_vhs_filenames(self):
        vhs = (True, ["/tmp/frame.png", "/tmp/render.mp4", "/tmp/render-audio.mp4"])
        self.assertEqual(nodes._pick_video_path("", vhs), "/tmp/render-audio.mp4")
        self.assertEqual(nodes._pick_video_path("/tmp/explicit.mov", vhs), "/tmp/explicit.mov")

    def test_missing_api_key_returns_empty_for_free_trial(self):
        with mock.patch.dict(os.environ, {"MATCHY_ENHANCE_KEY": "", "MATCHY_API_KEY": ""}, clear=False):
            self.assertEqual(nodes._resolve_api_key(""), "")

    def test_zero_key_free_trial_uses_poll_token_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = os.path.join(tmp, "input")
            out_dir = os.path.join(tmp, "output")
            os.makedirs(in_dir)
            os.makedirs(out_dir)
            clip_path = os.path.join(in_dir, "wan_out.mp4")
            with open(clip_path, "wb") as fh:
                fh.write(FAKE_MP4)

            seen = []

            class _MockOpener:
                def open(self, req, timeout=180):
                    url = req.full_url if hasattr(req, "full_url") else req
                    seen.append((req.get_method(), url, {k.lower(): v for k, v in req.header_items()}))
                    if url.endswith("/api/enhance/clips"):
                        return _FakeResp(json.dumps({"id": VALID_CLIP_ID, "poll_token": "b" * 64}).encode())
                    if url.endswith(f"/api/enhance/clips/{VALID_CLIP_ID}"):
                        return _FakeResp(json.dumps({"status": "done", "clean": False, "result": "/api/enhance/file/out.preview?exp=9&sig=b"}).encode())
                    return _FakeResp(b"PREVIEW-MP4")

            with mock.patch.dict(os.environ, {"MATCHY_ENHANCE_KEY": "", "MATCHY_API_KEY": ""}, clear=False):
                with mock.patch.object(nodes, "_get_allowed_input_dirs", return_value=[os.path.realpath(in_dir)]):
                    with mock.patch.object(nodes, "_get_output_dir", return_value=os.path.realpath(out_dir)):
                        with mock.patch.object(nodes, "_build_https_opener", return_value=_MockOpener()):
                            saved = nodes.MatchyEnhanceVideoFileNode().enhance(
                                filename_prefix="wan_trial",
                                video_path=clip_path,
                                mode="upscale",
                            )[0]

            self.assertTrue(os.path.isfile(saved))
            self.assertNotIn("authorization", seen[0][2])
            self.assertEqual(seen[0][2].get("x-source"), "comfyui-enhance")
            self.assertEqual(seen[0][2].get("x-mode"), "upscale")
            self.assertNotIn("authorization", seen[1][2])
            self.assertEqual(seen[1][2].get("x-enhance-token"), "b" * 64)
            self.assertNotIn("authorization", seen[2][2])

    def test_enhance_file_end_to_end_happy_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = os.path.join(tmp, "input")
            out_dir = os.path.join(tmp, "output")
            os.makedirs(in_dir)
            os.makedirs(out_dir)
            clip_path = os.path.join(in_dir, "wan_out.mp4")
            with open(clip_path, "wb") as fh:
                fh.write(FAKE_MP4)

            seen = []

            class _MockOpener:
                def open(self, req, timeout=180):
                    url = req.full_url if hasattr(req, "full_url") else req
                    seen.append((req.get_method(), url, dict(req.header_items())))
                    if url.endswith("/api/enhance/clips"):
                        return _FakeResp(json.dumps({"id": VALID_CLIP_ID, "poll_token": "a" * 64}).encode())
                    if url.endswith(f"/api/enhance/clips/{VALID_CLIP_ID}"):
                        return _FakeResp(json.dumps({"status": "done", "clean": True, "result": "/api/enhance/file/out.clean?exp=9&sig=b"}).encode())
                    return _FakeResp(b"ENHANCED-MP4")

            with mock.patch.dict(os.environ, {"MATCHY_ENHANCE_KEY": "ohf_live_test"}, clear=False):
                with mock.patch.object(nodes, "_get_allowed_input_dirs", return_value=[os.path.realpath(in_dir)]):
                    with mock.patch.object(nodes, "_get_output_dir", return_value=os.path.realpath(out_dir)):
                        with mock.patch.object(nodes, "_build_https_opener", return_value=_MockOpener()):
                            saved = nodes.MatchyEnhanceVideoFileNode().enhance(
                                filename_prefix="wan_finish",
                                video_path=clip_path,
                                mode="realism",
                            )[0]

            self.assertTrue(os.path.isfile(saved))
            with open(saved, "rb") as fh:
                self.assertEqual(fh.read(), b"ENHANCED-MP4")
            self.assertEqual(seen[0][0], "POST")
            self.assertEqual(seen[0][1], "https://studio.matchylabs.xyz/api/enhance/clips")
            self.assertEqual({k.lower(): v for k, v in seen[0][2].items()}.get("x-mode"), "realism")
            # Download request must not send Authorization header
            self.assertEqual(seen[2][0], "GET")
            self.assertNotIn("Authorization", seen[2][2])
            self.assertNotIn("authorization", {k.lower() for k in seen[2][2]})

    def test_images_node_rejects_over_15s_before_upload(self):
        class _FakeTensor:
            shape = (400, 64, 64, 3)

        with self.assertRaises(ValueError) as ctx:
            nodes.MatchyEnhanceImagesNode().enhance(_FakeTensor(), fps=16.0)
        self.assertIn("15s", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

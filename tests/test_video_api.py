"""验证视频 API 配置和 Seedance 路径拼接。"""

import unittest

from video_api import VideoApiConfig, resolve_aspect_ratio


class VideoApiConfigTests(unittest.TestCase):
    def test_seedance_endpoints_accept_root_or_v1_base(self) -> None:
        root = VideoApiConfig(base_url="https://api.klong.lat", api_key="k", model="seedance2.5-flash")
        self.assertEqual(root.submit_url, "https://api.klong.lat/v1/videos")
        self.assertEqual(root.task_url("abc"), "https://api.klong.lat/v1/videos/abc")
        v1 = VideoApiConfig(base_url="https://api.klong.lat/v1", api_key="k", model="seedance2.5-flash")
        self.assertEqual(v1.submit_url, "https://api.klong.lat/v1/videos")

    def test_defaults_follow_seedance_flash(self) -> None:
        config = VideoApiConfig()
        self.assertEqual(config.model, "seedance2.5-flash")
        self.assertEqual(config.resolution, "480p")
        self.assertEqual(config.default_seconds, 4)

    def test_auto_aspect_uses_closest_supported_ratio(self) -> None:
        self.assertEqual(resolve_aspect_ratio("seedance2.5-flash", "Auto", 1920, 1080), "16:9")
        self.assertEqual(resolve_aspect_ratio("seedance2.5-flash", "Auto", 1080, 1920), "9:16")
        self.assertEqual(resolve_aspect_ratio("seedance2.5-flash", "Auto", 0, 0), "16:9")
        self.assertEqual(resolve_aspect_ratio("seedance2.5-flash", "4:3", 1920, 1080), "4:3")

    def test_invalid_duration_range_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            VideoApiConfig(min_seconds=10, max_seconds=5)

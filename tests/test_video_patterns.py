"""验证视频触发模板、角色列表和秒数解析。"""

import unittest
from importlib import import_module
from pathlib import Path
from types import ModuleType

import sys


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "little_flower_draw_video_pattern_tests"
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
video_patterns = import_module(f"{PACKAGE}.video_patterns")
match_video_request = video_patterns.match_video_request
validate_templates = video_patterns.validate_templates


TEMPLATES = ["小花视频{角色名列表} {秒数} {提示词}"]


class VideoPatternTests(unittest.TestCase):
    def test_role_list_and_seconds_are_parsed(self) -> None:
        result = match_video_request(
            "小花视频 小明、小红 8秒 在公园散步",
            TEMPLATES,
            role_names=["小明", "小红"],
            role_separators="@、，,；;+/和 ",
        )
        assert result is not None
        self.assertEqual(result.role_names, ["小明", "小红"])
        self.assertEqual(result.seconds, 8.0)
        self.assertEqual(result.prompt, "在公园散步")

    def test_prompt_without_roles_or_seconds(self) -> None:
        result = match_video_request(
            "小花视频 一只猫在雨夜奔跑",
            TEMPLATES,
            role_names=["小明"],
            role_separators="@、，,；;+/和 ",
        )
        assert result is not None
        self.assertEqual(result.role_names, [])
        self.assertIsNone(result.seconds)
        self.assertEqual(result.prompt, "一只猫在雨夜奔跑")

    def test_invalid_template_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            validate_templates(["小花视频 {未知}"])

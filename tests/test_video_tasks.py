"""验证视频任务序号、队列和状态持久化。"""

from pathlib import Path
from tempdir import TemporaryDirectory
import unittest

from video_tasks import VideoTaskStore


class VideoTaskStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = VideoTaskStore(Path(self.temporary.name) / "data")

    def create(self, key: str = "video-1"):
        return self.store.create(
            command_id="视频绘画", mode="generate", requester_id="20001",
            requester_group_name="", requester_qq_name="测试", group_id="", account_id="99999",
            scope="", source_message_id=key, source_key=key, prompt="一只猫", final_prompt="一只猫",
            role_names=[], api_profile_id="default", api_model="seedance2.5-flash",
            resolution="480p", aspect_ratio="Auto", seconds=4,
            images=[b"image"], videos=[b"video"], allow_multiple=True,
        )

    def test_ids_start_at_one_and_assets_are_saved(self) -> None:
        first = self.create("a")
        second = self.create("b")
        self.assertEqual((first.id, second.id), (1, 2))
        self.assertEqual(len(first.reference_paths), 2)
        self.assertTrue(all(Path(path).is_file() for path in first.reference_paths))

    def test_queue_claim_and_succeed(self) -> None:
        task = self.create()
        claimed = self.store.claim_next()
        assert claimed is not None
        self.assertEqual(claimed.id, task.id)
        self.assertEqual(claimed.status, "running")
        finished = self.store.succeed(task.id, "output.mp4", "", {"size": 3}, {"status": "completed"})
        self.assertEqual(finished.status, "succeeded")
        history, total = self.store.list_history()
        self.assertEqual((len(history), total), (1, 1))

    def test_running_task_is_failed_on_recovery(self) -> None:
        task = self.create()
        self.store.claim_next()
        recovered = self.store.recover_running()
        self.assertEqual([item.id for item in recovered], [task.id])
        self.assertEqual(recovered[0].status, "failed")

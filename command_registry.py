"""聊天指令注册表：新增指令时只需要在这里登记一次。"""

from dataclasses import dataclass
from typing import Dict, Tuple


@dataclass(frozen=True)
class CommandSpec:
    """一个可配置权限的聊天指令。"""

    command_id: str
    label: str
    description: str


COMMAND_SPECS: Tuple[CommandSpec, ...] = (
    CommandSpec("登记角色", "登记角色", "用附图或引用图片登记、覆盖角色"),
    CommandSpec("查看角色", "查看角色", "查看角色当前保存的图片"),
    CommandSpec("角色列表", "角色列表", "查看角色库中的角色数量和全部名字"),
    CommandSpec("排行榜", "排行榜", "统计角色参与绘图的次数并以图片展示"),
    CommandSpec("烧鸡排行榜", "烧鸡排行榜", "统计图片或提示词不合规的历史任务次数并以图片展示"),
    CommandSpec("帮助", "帮助", "以图片汇总当前可用的指令和模板"),
    CommandSpec("自由绘画", "自由绘画", "不依赖角色库，按提示词自由作画，可选参考图"),
    CommandSpec("单角色替换", "单角色替换", "参考图角色替换为角色库中的一个角色"),
    CommandSpec("双角色替换", "双角色替换", "参考图角色替换为角色库中的两个角色"),
    CommandSpec("多人替换", "多人替换", "参考图角色替换为角色库中的多个角色"),
    CommandSpec("视频绘画", "视频绘画", "用提示词和消息素材生成视频"),
)

ACTION_COMMANDS: Dict[str, str] = {
    "register": "登记角色",
    "view": "查看角色",
    "list": "角色列表",
    "ranking": "排行榜",
    "violation_ranking": "烧鸡排行榜",
    "help": "帮助",
}

DRAWING_COMMANDS: Dict[str, str] = {
    "free": "自由绘画",
    "replace": "单角色替换",
    "together": "双角色替换",
    "group": "多人替换",
}

DRAWING_COMMAND_IDS = frozenset(DRAWING_COMMANDS.values())
VIDEO_COMMANDS: Dict[str, str] = {"video": "视频绘画"}

COMMAND_IDS: Tuple[str, ...] = tuple(spec.command_id for spec in COMMAND_SPECS)


def command_label(command_id: str) -> str:
    for spec in COMMAND_SPECS:
        if spec.command_id == command_id:
            return spec.label
    raise ValueError(f"未登记的指令: {command_id}")

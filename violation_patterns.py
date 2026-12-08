"""图片接口内容审核拒绝的统一关键词。

同步 HTTP 错误、异步任务失败和烧鸡排行榜必须共用同一套判断，
避免出现“排行榜算不合规、回复却按普通失败处理”的分叉。
"""

VIOLATION_KEYWORDS = (
    "内容政策",
    "内容审核",
    "审核",
    "违规",
    "不合规",
    "违反",
    "敏感",
    "防护限制",
    "修改提示语",
    "content policy",
    "safety",
    "unsafe",
    "moderation",
    "裸露",
    "色情",
    "情色",
    "性暗示",
    "生殖",
    "欺诈",
    "诈骗",
    "无法按照原图",
    "无法按原图",
    "拒绝生成",
    "抱歉，我无法",
)


def is_violation_text(text: str) -> bool:
    """判断上游错误文本是否属于内容审核拒绝。"""
    lowered = str(text or "").lower()
    return any(keyword in lowered for keyword in VIOLATION_KEYWORDS)


def violation_like_patterns() -> tuple[str, ...]:
    """返回用于 SQL LIKE 的统一匹配模式。"""
    return tuple(f"%{keyword}%" for keyword in VIOLATION_KEYWORDS)

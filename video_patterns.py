"""视频触发模板与“角色列表 + 秒数 + 提示词”解析。"""

from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import re

from .trigger_syntax import normalize_template_key, split_mention_requirement


ROLE_FIELD = "{角色名列表}"
SECONDS_FIELD = "{秒数}"
SECONDS_ALIAS = "{x秒}"
PROMPT_FIELD = "{提示词}"
_ALLOWED = {ROLE_FIELD, SECONDS_FIELD, SECONDS_ALIAS, PROMPT_FIELD}
_SECONDS_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*秒")


@dataclass(frozen=True)
class VideoCandidate:
    role_names: List[str]
    prompt: str
    seconds: Optional[float]


def validate_templates(templates: List[str]) -> None:
    if not templates:
        raise ValueError("视频绘画至少需要一个触发模板")
    for template in templates:
        _, body = split_mention_requirement(template)
        fields = re.findall(r"\{([^{}]+)\}", body)
        unknown = set(fields) - {field[1:-1] for field in _ALLOWED}
        if unknown:
            raise ValueError("视频模板包含未知占位符: " + "、".join(sorted(unknown)))
        if fields.count(PROMPT_FIELD[1:-1]) != 1:
            raise ValueError("视频模板必须包含一个 {提示词}")
        for field in (ROLE_FIELD, SECONDS_FIELD, SECONDS_ALIAS):
            if fields.count(field[1:-1]) > 1:
                raise ValueError(f"视频模板只能包含一个 {field}")
        if not any(field in body for field in (ROLE_FIELD, SECONDS_FIELD, SECONDS_ALIAS)):
            raise ValueError("视频模板需要 {角色名列表} 或 {秒数}")


def _role_tokens(value: str, separators: str) -> List[str]:
    chars = "".join(re.escape(char) for char in dict.fromkeys(separators))
    parts = re.split(rf"[{chars}]", value)
    return [part.strip() for part in parts if part.strip()]


def _extract_roles(text: str, role_names: Sequence[str], separators: str) -> Tuple[List[str], str]:
    if not role_names:
        return [], text.strip()
    known = set(role_names)
    # 从开头逐段尝试角色名，支持空格分隔和配置中的角色分隔符。
    parts = re.split(r"(\s+)", text.strip())
    consumed = 0
    roles: List[str] = []
    for index, part in enumerate(parts):
        if not part or part.isspace():
            continue
        candidates = _role_tokens(part, separators)
        if not candidates or any(candidate not in known for candidate in candidates):
            break
        roles.extend(candidates)
        consumed = index + 1
    if not roles:
        return [], text.strip()
    return roles, "".join(parts[consumed:]).strip()


def match_video_request(
    text: str,
    templates: List[str],
    *,
    role_names: Sequence[str],
    role_separators: str,
    mentioned_bot: bool = False,
) -> Optional[VideoCandidate]:
    normalized = text.strip()
    for template in sorted(templates, key=lambda item: len(normalize_template_key(item)), reverse=True):
        requires_at, body = split_mention_requirement(template)
        if requires_at and not mentioned_bot:
            continue
        prefix = body.split(ROLE_FIELD if ROLE_FIELD in body else SECONDS_FIELD)[0]
        prefix = prefix.split(SECONDS_ALIAS)[0]
        prefix = prefix.split(PROMPT_FIELD)[0]
        if not normalized.startswith(prefix):
            continue
        rest = normalized[len(prefix) :].strip()
        match = _SECONDS_RE.search(rest)
        seconds = float(match.group(1)) if match else None
        if match:
            rest = (rest[: match.start()] + " " + rest[match.end() :]).strip()
        roles, prompt = _extract_roles(rest, role_names, role_separators)
        return VideoCandidate(roles, prompt, seconds)
    return None

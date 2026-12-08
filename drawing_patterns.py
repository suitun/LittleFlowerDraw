"""绘图关键词模板：自由绘画、单角色替换、双角色替换和多人替换的匹配。"""

from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

import re

from .trigger_syntax import normalize_template_key, split_mention_requirement


PROMPT_FIELD = "{提示词}"
EXTRA_FIELD = "{额外提示词}"
ROLE_FIELD = "{角色名}"
ROLE_ONE_FIELD = "{角色名1}"
ROLE_TWO_FIELD = "{角色名2}"
ROLE_LIST_FIELD = "{角色名列表}"

DRAWING_KIND_LABELS = {
    "free": "自由绘画",
    "replace": "单角色替换",
    "together": "双角色替换",
    "group": "多人替换",
}

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
DEFAULT_ROLE_SEPARATORS = "@、，,；;+/和"


def _dedupe_separators(value: str) -> str:
    return "".join(dict.fromkeys(value))


def _role_patterns(separators: str) -> Tuple[str, re.Pattern[str]]:
    chars = "".join(re.escape(char) for char in _dedupe_separators(separators))
    token = rf"[^\s{chars}]+"
    separator = rf"\s*[{chars}]\s*"
    leading_at = "@?" if "@" in separators else ""
    return (
        rf"{leading_at}{token}(?:{separator}{token})*",
        re.compile(separator),
    )


def _split_role_text(value: str, separators: str) -> List[str]:
    _, splitter = _role_patterns(separators)
    return [part.strip() for part in splitter.split(value) if part.strip()]


@dataclass(frozen=True)
class DrawingCandidate:
    """尚未解析角色图片的绘图请求。"""

    kind: str
    role_names: List[str]
    roles_text: str
    extra_prompt: str
    free_prompt: str = ""


def _validate_placeholders(template: str, allowed: Set[str]) -> None:
    fields = _PLACEHOLDER.findall(template)
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError("绘图模板包含未知占位符: " + "、".join(sorted(unknown)))
    for field in allowed:
        if fields.count(field) > 1:
            raise ValueError(f"绘图模板只能包含一次 {{{field}}}")


def _split_extra(template: str) -> Tuple[str, bool]:
    if template.count(EXTRA_FIELD) > 1:
        raise ValueError("绘图模板只能包含一个 {额外提示词}")
    if EXTRA_FIELD not in template:
        return template, False
    if not template.endswith(EXTRA_FIELD):
        raise ValueError("{额外提示词} 必须放在模板末尾")
    base = template[: -len(EXTRA_FIELD)]
    if not base or not base[-1].isspace():
        raise ValueError("{额外提示词} 前需要一个空格")
    return base.rstrip(), True


def _split_free_prompt(template: str, field: str) -> Tuple[str, bool]:
    if template.count(field) > 1:
        raise ValueError(f"自由绘画模板只能包含一个 {field}")
    if field not in template:
        return template, False
    if not template.endswith(field):
        raise ValueError(f"{field} 必须放在模板末尾")
    base = template[: -len(field)]
    if not base or not base[-1].isspace():
        raise ValueError(f"{field} 前需要一个空格")
    return base.rstrip(), True


def _literal(value: str) -> str:
    return "".join(r"\s*" if part.isspace() else re.escape(part) for part in re.split(r"(\s+)", value))


def _optional_extra(has_extra: bool) -> str:
    return r"(?:\s+(?P<extra>.*))?" if has_extra else ""


def _compile(
    template: str, kind: str, role_separators: str = DEFAULT_ROLE_SEPARATORS
) -> re.Pattern[str]:
    _, template = split_mention_requirement(template)
    role_pattern, _ = _role_patterns(role_separators)
    if kind == "free":
        if ROLE_LIST_FIELD in template:
            if PROMPT_FIELD in template and EXTRA_FIELD in template:
                raise ValueError("自由绘画模板不能同时包含 {提示词} 和 {额外提示词}")
            prompt_field = PROMPT_FIELD if PROMPT_FIELD in template else EXTRA_FIELD if EXTRA_FIELD in template else ""
            allowed = {"角色名列表"}
            if prompt_field:
                allowed.add(prompt_field[1:-1])
            _validate_placeholders(template, allowed)
            base, has_prompt = _split_free_prompt(template, prompt_field) if prompt_field else (template, False)
            prefix, suffix = base.split(ROLE_LIST_FIELD)
            prompt_suffix = r"(?:\s+(?P<prompt>.*))?" if has_prompt else ""
            return re.compile(
                r"\A" + _literal(prefix) + rf"(?P<roles>{role_pattern})" + _literal(suffix) + prompt_suffix + r"\Z",
                re.DOTALL,
            )
        _validate_placeholders(template, {"提示词"})
        if template.count(PROMPT_FIELD) != 1:
            raise ValueError("自由绘画模板必须包含一个 {提示词} 或 {角色名列表}")
        prefix, suffix = template.split(PROMPT_FIELD)
        return re.compile(
            r"\A" + _literal(prefix) + r"(?P<prompt>.*?)" + _literal(suffix) + r"\Z",
            re.DOTALL,
        )
    if kind == "replace":
        _validate_placeholders(template, {"角色名", "额外提示词"})
        if template.count(ROLE_FIELD) != 1:
            raise ValueError("单角色替换模板必须且只能包含一个 {角色名}")
        base, has_extra = _split_extra(template)
        prefix, suffix = base.split(ROLE_FIELD)
        return re.compile(r"\A" + _literal(prefix) + r"(?P<role>\S+)" + _literal(suffix) + _optional_extra(has_extra) + r"\Z")

    if kind == "together":
        _validate_placeholders(template, {"角色名1", "角色名2", "额外提示词"})
        if template.count(ROLE_ONE_FIELD) != 1 or template.count(ROLE_TWO_FIELD) != 1:
            raise ValueError("双角色替换模板必须各包含一次 {角色名1} 和 {角色名2}")
        base, has_extra = _split_extra(template)
        pair = ROLE_ONE_FIELD + ROLE_TWO_FIELD
        if pair not in base:
            raise ValueError("{角色名1} 和 {角色名2} 必须相邻")
        prefix, suffix = base.split(pair)
        return re.compile(r"\A" + _literal(prefix) + r"(?P<roles>.+?)" + _literal(suffix) + _optional_extra(has_extra) + r"\Z")

    if kind == "group":
        _validate_placeholders(template, {"角色名列表", "额外提示词"})
        if template.count(ROLE_LIST_FIELD) != 1:
            raise ValueError("多人替换模板必须且只能包含一个 {角色名列表}")
        base, has_extra = _split_extra(template)
        prefix, suffix = base.split(ROLE_LIST_FIELD)
        return re.compile(
            r"\A" + _literal(prefix) + rf"(?P<roles>{role_pattern})" + _literal(suffix) + _optional_extra(has_extra) + r"\Z"
        )

    raise ValueError(f"未知绘图类型: {kind}")


def validate_templates(templates: List[str], kind: str) -> None:
    if not templates:
        raise ValueError(f"{DRAWING_KIND_LABELS[kind]}至少需要一个触发模板")
    for template in templates:
        _compile(template, kind)


def _candidate(
    match: re.Match[str], kind: str, role_separators: str = DEFAULT_ROLE_SEPARATORS
) -> DrawingCandidate:
    extra = (match.groupdict().get("extra") or "").strip()
    if kind == "free":
        roles_text = (match.groupdict().get("roles") or "").strip()
        if roles_text:
            free_prompt = (match.groupdict().get("prompt") or "").strip()
            return DrawingCandidate(
                "free",
                _split_role_text(roles_text, role_separators),
                roles_text,
                "",
                free_prompt=free_prompt,
            )
        return DrawingCandidate(
            "free", [], "", "", free_prompt=match.group("prompt").strip()
        )
    if kind == "replace":
        return DrawingCandidate(kind, [match.group("role").strip()], "", extra)
    roles_text = match.group("roles").strip()
    if kind == "group":
        return DrawingCandidate(
            kind, _split_role_text(roles_text, role_separators), roles_text, extra
        )
    return DrawingCandidate(kind, [], roles_text, extra)


def match_drawing_request(
    text: str,
    replace_templates: List[str],
    together_templates: List[str],
    group_templates: List[str],
    free_templates: Optional[List[str]] = None,
    *,
    mentioned_bot: bool = False,
    role_separators: str = DEFAULT_ROLE_SEPARATORS,
) -> Optional[DrawingCandidate]:
    """按模板字面长度优先匹配，避免短别名截获更长模板。"""
    rules = [
        (len(normalize_template_key(template)), "replace", template)
        for template in replace_templates
    ] + [
        (len(normalize_template_key(template)), "together", template)
        for template in together_templates
    ] + [
        (len(normalize_template_key(template)), "group", template)
        for template in group_templates
    ] + [
        (len(normalize_template_key(template)), "free", template)
        for template in (free_templates or [])
    ]
    rules.sort(key=lambda item: item[0], reverse=True)
    normalized = text.strip()
    for _, kind, template in rules:
        requires_at, body = split_mention_requirement(template)
        if requires_at and not mentioned_bot:
            continue
        match = _compile(body, kind, role_separators).fullmatch(normalized)
        if match is not None:
            return _candidate(match, kind, role_separators)
    return None

"""Task schema validation, dialogue whitelist compiler, and reference resolution."""
from __future__ import annotations

import json
import ipaddress
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
REQUIRED_KEYS = ("剧本名字", "task_ID", "角色名字", "台词", "时长", "提示词")
TASK_FILE_RE = re.compile(r"^(.+)\+([1-9]\d*)个任务$")
INVALID_FOLDER_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

V3_DIR_MAP: dict[str, tuple[str, ...]] = {
    "文字素材": ("文字素材", "01_输入资料/03_配音任务"),
    "角色音色素材": ("角色音色素材", "01_输入资料/01_角色音色参考"),
    "已生成视频": ("已生成视频", "02_生产成品/01_生成视频"),
    "已转mp3": ("已转mp3", "02_生产成品/02_MP3音频"),
    "apis": ("apis", "04_管理与记录/01_API配置"),
    "问题与改进log": ("问题与改进log", "04_管理与记录/03_问题与改进"),
}


@dataclass(frozen=True)
class Item:
    task_name: str
    source: str
    item_id: str
    script_name: str
    input_task_id: str
    role: str
    line: str
    seconds: str
    prompt: str

    @property
    def key(self) -> str:
        return f"{self.task_name}/{self.input_task_id}"


@dataclass(frozen=True)
class Reference:
    script_name: str
    role: str
    folder: Path
    videos: tuple[Path, ...]
    audios: tuple[Path, ...]


def resolve_project_dir(root: Path, logical_name: str, create: bool = False) -> Path:
    """Resolve either legacy compatibility path or canonical v3 directory."""
    candidates = V3_DIR_MAP.get(logical_name, (logical_name,))
    for rel in candidates:
        path = root / Path(rel)
        if path.exists():
            return path
    preferred = root / Path(candidates[0])
    if create:
        preferred.mkdir(parents=True, exist_ok=True)
    return preferred


def reference_key(script_name: str, role: str) -> str:
    return f"{script_name}\u241f{role}"


def safe_name(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .")
    return text[:100] or "item"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def validate_transport_url(url: str) -> urllib.parse.SplitResult:
    """Accept HTTPS URLs, plus HTTP URLs whose host is an explicit loopback."""
    try:
        parsed = urllib.parse.urlsplit(str(url).strip())
        hostname = parsed.hostname
        port = parsed.port
    except (TypeError, ValueError):
        raise ValueError("Invalid API endpoint URL") from None
    if not hostname or parsed.username or parsed.password or parsed.scheme.lower() not in {"https", "http"}:
        raise ValueError("API endpoints must use HTTPS and include a valid host")
    if parsed.scheme.lower() == "http":
        lowered = hostname.lower().rstrip(".")
        try:
            loopback = ipaddress.ip_address(lowered).is_loopback
        except ValueError:
            loopback = lowered == "localhost"
        if not loopback:
            raise ValueError("Plain HTTP is allowed only for loopback fixtures")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid API endpoint port")
    return parsed


def normalize_api_base_url(url: str) -> str:
    """Validate and normalize a Seedance base URL ending in ``/v1``."""
    parsed = validate_transport_url(url)
    if parsed.query or parsed.fragment or parsed.path not in {"", "/", "/v1", "/v1/"}:
        raise ValueError("API base URL must point to the service root or /v1")
    return urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, "/v1", "", ""))


def enforce_dialogue_whitelist(prompt: str, line: str) -> str:
    """Keep the target line exactly once inside a highest-priority whitelist clause."""
    prompt_without_line = prompt.replace(line, "目标台词")
    rule = (
        f"【最高优先级台词白名单——覆盖前文任何可能冲突的描述】成片中唯一允许人物发声的内容是："
        f"“{line}”。人物必须从头到尾只完整说这句话一次，字词与顺序必须完全一致。"
        "参考音视频只用于复刻音色和自然说话习惯，不得复述、继承或生成参考素材中的原台词、口头禅、旁白、第二人声及背景声音。"
        "目标句之前、之后和中间都不得说任何其他可辨识的字、词或声音内容；严禁添加开场白、"
        "称呼、回应、解释、语气词、口头禅、旁白、重复、改写、漏词、续写和第二句话。"
        "不要朗读提示词或表演说明。即使场景上下文暗示人物还会继续对话，也必须在目标句结束后保持静音。"
        "若无法严格遵守，宁可保持静音，也绝不能补充目标句之外的内容。"
    )
    return prompt_without_line.rstrip() + "\n\n" + rule


def duration_text(value: Any) -> str:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*秒?\s*", str(value))
    number = float(match.group(1)) if match else 4.0
    return str(int(number)) if number.is_integer() else str(number)


def output_name(item: Item, variant: int) -> str:
    line_label = safe_name(item.line)[:40]
    return f"{safe_name(item.input_task_id)}_{safe_name(item.role)}_{line_label}_v{variant:02d}.mp4"


def parse_voice_task_json(path: Path) -> list[Item]:
    filename = TASK_FILE_RE.fullmatch(path.stem)
    if not filename:
        raise ValueError(f"任务文件名不符合 task_id+N个任务.json：{path.name}")
    task_name = path.stem
    file_task_id = filename.group(1)
    declared_count = int(filename.group(2))
    data = read_json(path)
    if not isinstance(data, list) or not data:
        raise ValueError(f"{path.name}: JSON 根节点必须是非空数组；单任务也要使用 [{{...}}]")
    if len(data) != declared_count:
        raise ValueError(f"{path.name}: 文件名标注 {declared_count} 个任务，实际为 {len(data)} 个")
    width = max(3, len(str(len(data))))
    result: list[Item] = []
    expected = set(REQUIRED_KEYS)
    for index, raw in enumerate(data, 1):
        if not isinstance(raw, dict) or set(raw) != expected:
            raise ValueError(f"{path.name}: 第 {index} 项必须且只能包含：{'、'.join(REQUIRED_KEYS)}")
        values: dict[str, str] = {}
        for key in REQUIRED_KEYS:
            value = raw[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{path.name}: 第 {index} 项的“{key}”必须是非空字符串")
            values[key] = value.strip()
        if not re.fullmatch(r"[1-9]\d*秒", values["时长"]):
            raise ValueError(f"{path.name}: 第 {index} 项的“时长”必须类似“4秒”")
        for key in ("剧本名字", "角色名字"):
            if values[key] in {".", ".."} or INVALID_FOLDER_NAME.search(values[key]):
                raise ValueError(f"{path.name}: 第 {index} 项的“{key}”必须是安全的单层目录名")
        expected_item_task_id = f"{file_task_id}_{index}"
        if values["task_ID"] != expected_item_task_id:
            raise ValueError(
                f"{path.name}: 第 {index} 项的“task_ID”必须为“{expected_item_task_id}”"
            )
        if values["台词"] not in values["提示词"]:
            raise ValueError(f"{path.name}: 第 {index} 项的提示词未包含完整原台词")
        result.append(Item(
            task_name, path.name, f"{index:0{width}d}", values["剧本名字"], values["task_ID"],
            values["角色名字"], values["台词"], duration_text(values["时长"]), values["提示词"],
        ))
    if len({item.script_name for item in result}) != 1:
        raise ValueError(f"{path.name}: 同一个 JSON 文件内的“剧本名字”必须一致")
    return result


def discover_items(
    root: Path,
    task_ids: set[str] | None = None,
    input_task_ids: set[str] | None = None,
) -> tuple[list[Item], list[str]]:
    source_root = resolve_project_dir(root, "文字素材")
    if not source_root.is_dir():
        raise ValueError(f"文字素材目录不存在：{source_root}")
    task_files = sorted(
        (
            p for p in source_root.glob("*.json")
            if TASK_FILE_RE.fullmatch(p.stem)
            and (not task_ids or TASK_FILE_RE.fullmatch(p.stem).group(1) in task_ids)
        ),
        key=lambda p: p.name,
    )
    if not task_files:
        selected = "、".join(sorted(task_ids)) if task_ids else "task_id+N个任务.json"
        raise ValueError(f"未找到任务 JSON：{source_root}/{selected}")
    items: list[Item] = []
    warnings: list[str] = []
    seen_task_ids: dict[str, str] = {}
    for task_file in task_files:
        parsed = parse_voice_task_json(task_file)
        for item in parsed:
            previous = seen_task_ids.get(item.input_task_id)
            if previous:
                raise ValueError(
                    f"重复 task_ID：{item.input_task_id} 同时出现在 {previous} 和 {task_file.name}"
                )
            seen_task_ids[item.input_task_id] = task_file.name
        items.extend(
            item for item in parsed
            if not input_task_ids or item.input_task_id in input_task_ids
        )
    if input_task_ids:
        found = {item.input_task_id for item in items}
        missing = input_task_ids - found
        if missing:
            raise ValueError(f"未找到 input task_ID：{'、'.join(sorted(missing))}")
    return items, warnings


def selected_files(
    folder: Path,
    manifest: dict[str, Any],
    singular: str,
    plural: str,
    extensions: set[str],
) -> tuple[Path, ...]:
    raw = manifest.get(plural)
    if raw is None and manifest.get(singular):
        raw = [manifest[singular]]
    if raw is None:
        return tuple(sorted(
            (path for path in folder.iterdir() if path.is_file() and path.suffix.lower() in extensions),
            key=lambda path: path.name,
        ))
    if not isinstance(raw, list) or not raw or not all(isinstance(name, str) and name.strip() for name in raw):
        raise ValueError(f"{folder / 'reference.json'}: {plural} 必须是非空文件名数组")
    files = tuple(folder / name for name in raw)
    for path in files:
        if not path.resolve().is_relative_to(folder.resolve()):
            raise ValueError(f"指定参考素材必须位于角色目录内：{path}")
        if not path.is_file() or path.suffix.lower() not in extensions:
            raise ValueError(f"指定参考素材不存在或格式不支持：{path}")
    return files


def resolve_references(root: Path, items: list[Item]) -> tuple[dict[str, Reference], list[str]]:
    base = resolve_project_dir(root, "角色音色素材")
    result: dict[str, Reference] = {}
    errors: list[str] = []
    pairs = sorted({(item.script_name, item.role) for item in items})
    for script_name, role in pairs:
        script_folder = base / script_name
        aliases_path = script_folder / "角色映射.json"
        aliases = read_json(aliases_path) if aliases_path.exists() else {}
        mapped_role = str(aliases.get(role, role)) if isinstance(aliases, dict) else role
        folder = script_folder / mapped_role
        if not folder.is_dir():
            errors.append(f"剧本 {script_name} / 角色 {role}: 找不到素材目录 {folder}")
            continue
        manifest_path = folder / "reference.json"
        manifest = read_json(manifest_path) if manifest_path.exists() else {}
        if not isinstance(manifest, dict):
            errors.append(f"{manifest_path}: 根节点必须是对象")
            continue
        try:
            videos = selected_files(folder, manifest, "video", "videos", VIDEO_EXTS)
            audios = selected_files(folder, manifest, "audio", "audios", AUDIO_EXTS)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if not videos:
            errors.append(f"剧本 {script_name} / 角色 {role}: 缺少参考视频；每个请求必须上传一个视频")
            continue
        key = reference_key(script_name, role)
        result[key] = Reference(script_name, role, folder, videos, audios)
    return result, errors


def override_reference_audio(refs: dict[str, Reference], values: list[str]) -> None:
    """Replace one role's audio bundle for this run without changing its manifest."""
    for value in values:
        if "=" not in value:
            raise ValueError("--reference-audio 格式应为 角色=绝对音频路径")
        role, raw_path = value.split("=", 1)
        role = role.strip()
        path = Path(raw_path.strip())
        matches = [key for key, ref in refs.items() if ref.role == role]
        if len(matches) != 1:
            raise ValueError(f"--reference-audio 无法唯一匹配角色：{role}")
        if not path.is_absolute() or not path.is_file() or path.suffix.lower() not in AUDIO_EXTS:
            raise ValueError(f"指定参考音频不存在或格式不支持：{path}")
        key = matches[0]
        ref = refs[key]
        refs[key] = Reference(ref.script_name, ref.role, ref.folder, ref.videos, (path,))

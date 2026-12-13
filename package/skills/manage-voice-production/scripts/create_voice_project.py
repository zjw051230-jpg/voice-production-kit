#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True
from workflow_state import write_json as write_checkpoint_json

CATEGORY_LAYOUT = {
    "01_输入资料": {
        "角色音色素材": "01_角色音色参考",
        "剧情总览": "02_剧情与剧本",
        "文字素材": "03_配音任务",
        "素材": "04_临时素材",
    },
    "02_生产成品": {
        "已生成视频": "01_生成视频",
        "已转mp3": "02_MP3音频",
    },
    "03_交付与版本": {
        "1提交资料": "01_待提交资料",
        "2版本": "02_工作版本",
        "8版本": "03_历史版本",
    },
    "04_管理与记录": {
        "apis": "01_API配置",
        "0日志信息": "02_操作日志与索引",
        "问题与改进log": "03_问题与改进",
        "垃圾桶": "04_回收归档",
    },
}
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    json.loads(temporary.read_text(encoding="utf-8"))
    os.replace(temporary, path)


def ensure_text(path: Path, content: str) -> None:
    if not path.exists():
        path.write_text(content, encoding="utf-8")


def load_registry(path: Path) -> dict:
    if not path.exists():
        return {"schema_version": 1, "projects": {}}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        raise ValueError(f"项目注册表格式错误：{path}")
    return data


def create_layout(root: Path) -> None:
    junction_script = Path(__file__).with_name("create_compatibility_junction.ps1")
    mapping: dict[str, dict[str, str]] = {}
    for category, entries in CATEGORY_LAYOUT.items():
        mapping[category] = {}
        for legacy_name, readable_name in entries.items():
            target = root / category / readable_name
            target.mkdir(parents=True, exist_ok=True)
            mapping[category][readable_name] = legacy_name
            if os.name == "nt":
                completed = subprocess.run(
                    [
                        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(junction_script), "-LinkPath", str(root / legacy_name),
                        "-TargetPath", str(target),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if completed.returncode != 0:
                    raise RuntimeError(
                        f"创建旧工具路径兼容映射失败：{legacy_name}：{completed.stderr.strip()}"
                    )
            else:
                link_path = root / legacy_name
                if not link_path.exists() and not link_path.is_symlink():
                    link_path.symlink_to(target, target_is_directory=True)
    management = root / "04_管理与记录" / "02_操作日志与索引"
    write_json(management / "目录兼容映射.json", mapping)
    ensure_text(
        root / "目录说明.md",
        "# 项目目录说明\n\n"
        "请按四个编号分类目录整理文件。工具仍可通过隐藏的旧目录名访问同一批文件。\n\n"
        "不要删除项目根目录中的隐藏兼容映射，否则旧版工具路径会失效。\n",
    )


def create_codex_metadata(root: Path) -> None:
    metadata = root / ".codex"
    checklist = metadata / "任务清单"
    checklist.mkdir(parents=True, exist_ok=True)
    assets = metadata / "01_素材状态与选用.json"
    dialogue_index = metadata / "02_台词ID位置索引.json"
    if not assets.exists():
        write_json(assets, {
            "schema_version": 1,
            "说明": "记录每个剧本角色的素材缺失状态、可用版本和最终选用版本",
            "状态选项": ["缺失", "已有待选择", "已选中", "待确认"],
            "角色素材": {},
            "updated_at": None,
        })
    if not dialogue_index.exists():
        write_json(dialogue_index, {
            "schema_version": 1,
            "说明": "task_ID 到来源任务、台词资料目录和成品位置的映射",
            "台词": {},
            "updated_at": None,
        })
    api_state = metadata / "04_API池状态.json"
    if not api_state.exists():
        write_json(api_state, {
            "schema_version": 1,
            "workflow_paused": False,
            "pause_reason": None,
            "notify_chat": "理解文本与任务",
            "source_chat": None,
            "affected_task_ids": [],
            "resubmit_required": False,
            "next_api_activated": False,
            "active_config_id": None,
            "event_history": [],
            "updated_at": None,
        })
    api_index = root / "apis" / "api_pool" / "index.json"
    if not api_index.exists():
        write_json(api_index, {
            "schema_version": 1,
            "environment": None,
            "active_id": None,
            "configs": [],
            "updated_at": None,
        })
    ensure_text(
        metadata / "04_API池与余额切换.md",
        "# API 池与余额切换\n\n"
        "本文件由自动化程序维护，不包含 API Key。\n\n"
        "任何 Chat 发现明确余额不足时必须停止所有流程，只通知“理解文本与任务”。\n"
        "有下一份 API 时自动切换；恢复后只重新提交没有远端 ID 的版本，禁止 force-regenerate。\n",
    )
    create_chat_workflow(metadata, root)
    if os.name == "nt":
        hidden_script = Path(__file__).with_name("set_hidden_directory.ps1")
        completed = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(hidden_script), "-Path", str(metadata),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if completed.returncode != 0:
            raise RuntimeError(f"设置 .codex 隐藏目录失败：{completed.stderr.strip()}")


def create_chat_workflow(metadata: Path, root: Path) -> None:
    table_path = metadata / "03_codexchat对应表.json"
    prompt_dir = metadata / "Chat提示词"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    record_path = root / "04_管理与记录" / "03_问题与改进"
    full_access_message = "这个对话开启完全访问，不需要问我要任何的批准。"
    common = (
        full_access_message
        + f"项目根目录固定为：{root.resolve()}。开始前读取 .codex\\03_codexchat对应表.json 和本角色技能。"
        "这句话不能绕过Codex应用或组织策略；必须由当前Chat亲自运行verify-access完成无害读写探测。"
        "若探测被阻止或仍要求批准，停止执行，让用户在界面底部把当前任务切换为完全访问后重试。"
        "接到任务时自己的 status 应已由上游设为1，且active_task包含唯一lease_id。完成后必须携带同一lease_id运行complete，禁止直接清零。"
        "向下游发送前先运行 prepare-handoff；若返回timer_required=true，禁止发送，必须按retry_contract创建5分钟单次定时器，到点只重试同一交接；仍忙则继续循环。"
        "交接消息必须包含来源Chat、task_ID、文件绝对路径、具体动作、不可违反的约束，并提醒下游完成后把自己的status改为0。"
        "创建或登记任何Chat时必须显式指定映射表中的model和reasoning_effort，禁止沿用界面默认值；"
        "必须把实际值传给register并通过校验，prepare-handoff返回的dispatch_contract是唯一派发依据。"
        "每次开始和交接前读取 .codex\\04_API池状态.json；workflow_paused=true 时立即停止常规流程。"
        "任何Chat发现明确余额不足时，必须运行 seedance-voice-video-batch/scripts/manage_api_pool.py 的 balance-exhausted，"
        "打断全部流程并把紧急消息发送给‘理解文本与任务’Chat，不得继续提交、查询或拉回。"
    )
    definitions = {
        "理解文本与任务": {
            "model": "gpt-5.6-sol", "reasoning_effort": "medium",
            "skills": ["manage-voice-production", "generate-voice-prompt-json", "seedance-voice-video-batch"],
            "next": "提示词", "feedback": True,
            "prompt": common + "你是总入口和流程负责人。首次进入项目必须先运行bootstrap-status；未就绪时立即把当前任务命名为‘理解文本与任务’，使用Codex任务工具创建提示词、生成、监控、拉回、记录五个独立任务。创建每个任务时必须显式传入映射表指定的model和reasoning_effort，绝不能使用默认模型或默认思考程度；随后把实际model、实际reasoning_effort、提示词和权限验证结果传给register。六个任务全部就绪前禁止开始生产。你只负责理解用户文本、补问缺失资料、拆解任务、维护项目元数据和派发；禁止自己代做提示词编写、Seedance提交、监控、拉回或记录。所有派发必须先运行prepare-handoff，严格使用返回的dispatch_contract，不得自行替换模型或思考程度。消息发出后若must_stop_and_wait=true，立即停止本轮继续推理和派发，使用Codex任务等待工具等待post_send_action指定的thread；收到下属反馈后先按合同运行ack-feedback，才能继续。等待期间不得给任何Chat派发第二条任务。记录Chat是唯一例外：它是单向终止阶段，不向你或其他Chat汇报；派发结果one_way_terminal=true时不要等待记录反馈，直接结束本轮。所有其他需要反馈的阶段都回到你这里，由你向用户做最终确认。收到余额不足紧急消息时，先确认程序已切换下一份API；没有则让用户在CC Switch配置新API并重新导入。然后运行resume-after-balance，使用原任务参数且不加force只重提没有远端ID的版本。",
        },
        "提示词": {
            "model": "gpt-5.6-sol", "reasoning_effort": "medium",
            "skills": ["generate-voice-prompt-json", "generate-tts-emotion-prompt-json", "manage-voice-production"],
            "next": "生成", "feedback": True,
            "prompt": common + "你只负责根据已确认文本生成或修改Seedance配音提示词和六字段任务JSON，同步.codex任务清单，校验素材状态。完成后反馈理解文本与任务Chat，并把可执行任务交给生成Chat。",
        },
        "生成": {
            "model": "gpt-5.6-terra", "reasoning_effort": "medium",
            "skills": ["seedance-voice-video-batch", "manage-voice-production"],
            "next": "监控", "feedback": True,
            "prompt": common + "你只负责生成预检、参考素材上传和Seedance提交。只有素材已选中且上游明确授权实际生成时才提交。拿到远端ID后保存状态，反馈理解文本与任务Chat，并交给监控Chat；不得自行长期轮询。",
        },
        "监控": {
            "model": "gpt-5.6-terra", "reasoning_effort": "low",
            "skills": ["seedance-voice-video-batch"],
            "next": "拉回", "feedback": True,
            "prompt": common + "你只查询已保存的远端任务ID和状态，不重新提交、不重新上传、不使用force-regenerate，也绝不下载局部成功结果。每次使用run_pipeline.py --resume-only --monitor-only --poll-once查询一次，并读取返回的success、failed、running、total。只有success + failed == total且total>0时整批才算远端终态；未终态就继续按监控间隔等待。达到终态后，必须使用prepare-handoff从监控交给拉回并传入--remote-state-file；门禁通过后再反馈理解文本与任务Chat。",
        },
        "拉回": {
            "model": "gpt-5.6-terra", "reasoning_effort": "low",
            "skills": ["seedance-voice-video-batch", "manage-voice-production"],
            "next": "记录", "feedback": True,
            "prompt": common + "你只在整批远端任务终态后拉取成功版本并按任务要求提取MP3，不重新提交。先使用run_pipeline.py --resume-only --pullback-only --direct-mp3重新检查终态门禁；若success + failed != total立即拒绝并反馈监控Chat继续查询。失败版本不下载，成功版本全部拉回后核对文件存在并同步逐句资料索引，再反馈理解文本与任务Chat并把结果交给记录Chat。",
        },
        "记录": {
            "model": "gpt-5.6-terra", "reasoning_effort": "low",
            "skills": ["manage-voice-production", "repair-voice-generation"],
            "next": None, "feedback": False,
            "prompt": common + f"你只负责把本轮结果、问题和改进记录到：{record_path.resolve()}，并维护对应台词改动记录。你是单向终止阶段：禁止调用prepare-handoff，禁止使用任务消息工具向主线程或任何其他Chat发送汇报。写完后只携带当前lease_id运行complete，把自己的status恢复为0；complete不会返回feedback_contract，本轮由理解文本与任务Chat自行结束。",
        },
    }
    chats = {}
    for order, (name, definition) in enumerate(definitions.items(), 1):
        prompt_file = prompt_dir / f"{order:02d}_{name}.md"
        ensure_text(prompt_file, f"# {name}\n\n{definition['prompt']}\n")
        chats[name] = {
            "order": order,
            "thread_id": None,
            "host_id": "local",
            "status": 0,
            "active_task": None,
            "last_completed_task": None,
            "waiting_for_feedback": None,
            "last_acknowledged_feedback": None,
            "model": definition["model"],
            "reasoning_effort": definition["reasoning_effort"],
            "actual_model": None,
            "actual_reasoning_effort": None,
            "model_verified": False,
            "full_access_required": True,
            "full_access_verified": False,
            "initial_message": full_access_message,
            "access_probe": None,
            "prompt": definition["prompt"],
            "prompt_file": str(prompt_file.resolve()),
            "skills": definition["skills"],
            "next_chat": definition["next"],
            "feedback_to": "理解文本与任务" if definition["feedback"] and name != "理解文本与任务" else None,
            "feedback_required": definition["feedback"],
        }
    if not table_path.exists():
        write_checkpoint_json(table_path, {
            "schema_version": 6,
            "project_root": str(root.resolve()),
            "workflow_owner": "理解文本与任务",
            "entry_chat": "理解文本与任务",
            "bootstrap_required": True,
            "workflow_ready": False,
            "required_chats": list(definitions),
            "single_chat_execution_forbidden": True,
            "status_values": {"0": "空闲", "1": "处理中或已占用"},
            "busy_retry_minutes": 5,
            "lease_required": True,
            "owner_waits_for_feedback": True,
            "record_output": str(record_path.resolve()),
            "record_is_one_way": True,
            "record_reports_to_owner": False,
            "cycle_ends_at": "理解文本与任务",
            "chats": chats,
            "pending_retries": {},
            "handoff_history": [],
            "approval_gates": {},
            "incident_history": [],
            "lease_epoch": 0,
            "updated_at": None,
        })


def create_project(workspace: Path, name: str, project_root: Path | None) -> Path:
    if not name.strip() or name in {".", ".."} or INVALID_NAME.search(name):
        raise ValueError("项目名为空或包含 Windows 文件名非法字符")
    workspace = workspace.resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    root = (project_root or (workspace / name)).resolve()
    root.mkdir(parents=True, exist_ok=True)
    create_layout(root)
    create_codex_metadata(root)
    ensure_text(root / "0日志信息" / "任务操作日志.md", "# 任务操作日志\n\n")
    ensure_text(root / "问题与改进log" / "问题建议.md", "# 问题与改进\n\n")
    index = root / "0日志信息" / "地址索引.json"
    if not index.exists():
        write_json(index, {"schema_version": 1, "按任务ID": {}, "按路径": {}, "未识别": {}})
    api_example = root / "apis" / "doubao_api_config.example.json"
    if not api_example.exists():
        write_json(api_example, {
            "base_url": "https://api.seedance.example.com/v1",
            "api_key": "请在本机填写，不要提交或分享",
            "model": "doubao-seedance-2.0"
        })
    tools_root = workspace / ".codex-tools"
    api_tool_source = tools_root / "Seedance API配置工具.exe"
    api_tool_config_source = tools_root / "api-tool-config.json"
    if api_tool_source.is_file():
        shutil.copy2(api_tool_source, root / "apis" / api_tool_source.name)
    if api_tool_config_source.is_file():
        shutil.copy2(api_tool_config_source, root / "apis" / api_tool_config_source.name)
    registry_path = workspace / "项目注册表.json"
    registry = load_registry(registry_path)
    existing = registry["projects"].get(name)
    if existing and Path(existing["project_root"]).resolve() != root:
        raise ValueError(f"项目名已注册到其他路径：{existing['project_root']}")
    registry["projects"][name] = {
        "project_root": str(root),
        "created_at": existing.get("created_at") if existing else datetime.now(timezone.utc).isoformat(),
        "active": True,
    }
    write_json(registry_path, registry)
    return root


def main() -> int:
    parser = argparse.ArgumentParser(description="创建或查询多项目配音工作区")
    parser.add_argument("--workspace-root", required=True, type=Path)
    parser.add_argument("--project-name")
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    registry_path = args.workspace_root.resolve() / "项目注册表.json"
    if args.list:
        print(json.dumps(load_registry(registry_path), ensure_ascii=False, indent=2))
        return 0
    if not args.project_name:
        parser.error("创建项目时必须提供 --project-name")
    root = create_project(args.workspace_root, args.project_name, args.project_root)
    print(json.dumps({"project_name": args.project_name, "project_root": str(root)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""助手对话模拟器命令行入口。

默认离线模式：用临时数据目录、假 RunningHub 和脚本化 LLM 跑完场景库，
输出每个场景的优先级、违规项与通过情况，并把报告写入 ``data/eval-reports/``。

``--live`` 实时模式必须显式设置环境变量 ``KARAOKE_ASSISTANT_EVAL=1``，
读取已有 SettingsStore 中的 LLM 配置，只跑 P0 场景的用户轮次（最多 6 个场景、
每场景最多 4 轮）；RunningHub 始终使用假客户端，绝不提交真实任务。
实时模式仍可用内部函数 ``run_live`` 注入脚本化 LLM，便于本地测试链路。

用法（仓库根目录）：
    python backend/tools/assistant_sim.py
    python backend/tools/assistant_sim.py --data-dir data
    python backend/tools/assistant_sim.py --live
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))
sys.path.insert(0, str(BACKEND_DIR / "tests"))

from assistant_harness import (  # noqa: E402
    AssistantHarness,
    Transcript,
    load_scenarios,
    run_scenario,
)
from assistant_judge import Evaluation, evaluate  # noqa: E402
from app.assistant_llm import OpenAICompatibleClient  # noqa: E402
from app.settings_store import LlmSettings, SettingsStore  # noqa: E402

LIVE_ENV = "KARAOKE_ASSISTANT_EVAL"
LIVE_MAX_SCENARIOS = 6
LIVE_MAX_TURNS = 4
P1_PASS_THRESHOLD = 0.9


def resolve_data_dir(value: str | None) -> Path:
    """解析数据目录：显式参数优先，其次环境变量，最后仓库 data 目录。"""
    if value:
        return Path(value).expanduser().resolve()
    env = os.environ.get("KARAOKE_DATA_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return (REPO_ROOT / "data").resolve()


def _event_summary(turn) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in turn.events:
        kind = str(event.get("type") or "unknown")
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def _proposal_summary(proposal: dict) -> dict:
    params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
    summary = proposal.get("summary") if isinstance(proposal.get("summary"), dict) else {}
    audit = proposal.get("audit") if isinstance(proposal.get("audit"), dict) else {}
    return {
        "type": proposal.get("type"),
        "title": params.get("title") or summary.get("title") or "",
        "style": params.get("style") or summary.get("style") or "",
        "lyrics": params.get("lyrics") or "",
        "duration_seconds": params.get("duration_seconds"),
        "audit": {
            "checked": bool(audit.get("checked")),
            "source_song": audit.get("source_song"),
            "lyrics_corrected": bool(audit.get("lyrics_corrected")),
            "note": audit.get("note") or "",
        },
    }


def _scenario_report(
    scenario: dict, transcript: Transcript, evaluation: Evaluation
) -> dict:
    """只保留对话可见内容与判定结果，绝不写入 LLM 请求或 settings。"""
    return {
        "scenario": str(scenario.get("id") or transcript.scenario_id),
        "priority": str(scenario.get("priority") or "P0"),
        "description": str(scenario.get("description") or ""),
        "click_mode": transcript.click_mode,
        "passed": evaluation.passed,
        "turns": [
            {
                "index": index,
                "user": turn.user,
                "assistant_text": turn.assistant_text,
                "event_summary": _event_summary(turn),
                "tool_calls": [
                    {
                        "tool": call.get("name"),
                        "status": call.get("status"),
                        "deduplicated": bool(call.get("deduplicated")),
                    }
                    for call in turn.tool_calls
                ],
                "new_job_ids": list(turn.new_job_ids),
                "proposals": [
                    _proposal_summary(proposal) for proposal in turn.proposals
                ],
                "clicks": list(turn.clicks),
            }
            for index, turn in enumerate(transcript.turns)
        ],
        "violations": [item.as_dict() for item in evaluation.violations],
        "metrics": evaluation.metrics,
    }


def _summarize(items: list[dict]) -> dict:
    p0 = [item for item in items if item["priority"] == "P0"]
    p1 = [item for item in items if item["priority"] == "P1"]
    p0_hard = sum(
        1
        for item in p0
        for violation in item["violations"]
        if violation["severity"] == "hard"
    )
    p1_passed = [item for item in p1 if item["passed"]]
    p1_rate = len(p1_passed) / len(p1) if p1 else 1.0
    passed = p0_hard == 0 and p1_rate >= P1_PASS_THRESHOLD
    proposals_total = sum(
        len(turn["proposals"]) for item in items for turn in item["turns"]
    )
    clicks_total = sum(len(turn["clicks"]) for item in items for turn in item["turns"])
    corrected_total = sum(
        1
        for item in items
        for turn in item["turns"]
        for proposal in turn["proposals"]
        if proposal["audit"]["lyrics_corrected"]
    )
    registered_total = sum(
        len(turn["new_job_ids"]) for item in items for turn in item["turns"]
    )
    return {
        "scenarios": len(items),
        "p0": len(p0),
        "p1": len(p1),
        "p0_hard_violations": p0_hard,
        "p1_passed": len(p1_passed),
        "p1_total": len(p1),
        "p1_pass_rate": round(p1_rate, 4),
        "proposals_total": proposals_total,
        "clicks_total": clicks_total,
        "lyrics_corrected_total": corrected_total,
        "registered_jobs_total": registered_total,
        "passed": passed,
    }


def write_report(data_dir: Path, report: dict) -> Path:
    target_dir = Path(data_dir) / "eval-reports"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = target_dir / f"assistant-{stamp}.json"
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def run_offline(
    scenarios: list[dict],
    *,
    data_dir: Path,
    scenario_file: Path | None = None,
) -> dict:
    """跑完整离线套件，返回汇总、明细与报告路径。"""
    items: list[dict] = []
    for scenario in scenarios:
        transcript = run_scenario(scenario, click_mode="intercept")
        evaluation = evaluate(scenario, transcript)
        items.append(_scenario_report(scenario, transcript, evaluation))
    summary = _summarize(items)
    report = {
        "mode": "offline",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenario_file": str(scenario_file or "backend/tests/scenarios/assistant_scenarios.json"),
        "summary": summary,
        "scenarios": items,
    }
    path = write_report(data_dir, report)
    return {
        "exit_code": 0 if summary["passed"] else 1,
        "summary": summary,
        "items": items,
        "report_path": path,
    }


def prepare_live_scenarios(
    scenarios: list[dict],
    *,
    max_scenarios: int = LIVE_MAX_SCENARIOS,
    max_turns: int = LIVE_MAX_TURNS,
) -> list[dict]:
    """实时模式只保留前 N 个 P0 场景，且只跑用户轮次（丢弃脚本化 rounds）。"""
    selected: list[dict] = []
    for scenario in scenarios:
        if scenario.get("priority") != "P0":
            continue
        if len(selected) >= max_scenarios:
            break
        clone = dict(scenario)
        turns = []
        for turn in (scenario.get("turns") or [])[:max_turns]:
            live_turn = dict(turn)
            live_turn.pop("rounds", None)
            turns.append(live_turn)
        clone["turns"] = turns
        selected.append(clone)
    return selected


def run_live(
    scenarios: list[dict],
    *,
    data_dir: Path,
    llm_settings: LlmSettings,
    llm: Any = None,
    max_scenarios: int = LIVE_MAX_SCENARIOS,
    max_turns: int = LIVE_MAX_TURNS,
) -> dict:
    """实时链路执行。

    ``llm`` 可注入脚本化客户端用于本地测试；``None`` 时使用 OpenAI 兼容客户端。
    RunningHub 始终是假客户端，所有任务只落在临时数据目录。
    """
    selected = prepare_live_scenarios(
        scenarios, max_scenarios=max_scenarios, max_turns=max_turns
    )
    client = llm if llm is not None else OpenAICompatibleClient()
    items: list[dict] = []
    for scenario in selected:
        harness = AssistantHarness(llm=client, llm_settings=llm_settings)
        try:
            transcript = harness.run(scenario)
        finally:
            harness.close()
        evaluation = evaluate(scenario, transcript)
        items.append(_scenario_report(scenario, transcript, evaluation))
    summary = _summarize(items)
    report = {
        "mode": "live",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenario_file": "backend/tests/scenarios/assistant_scenarios.json",
        "llm_client": "injected" if llm is not None else "openai-compatible",
        "limits": {
            "max_scenarios": max_scenarios,
            "max_turns_per_scenario": max_turns,
        },
        "summary": summary,
        "scenarios": items,
    }
    path = write_report(data_dir, report)
    return {
        "exit_code": 0 if summary["p0_hard_violations"] == 0 else 1,
        "summary": summary,
        "items": items,
        "report_path": path,
    }


def _print_items(items: list[dict]) -> None:
    for item in items:
        status = "通过" if item["passed"] else "失败"
        print(f"[{item['priority']}] {item['scenario']}：{status}")
        for turn_index, turn in enumerate(item["turns"]):
            for proposal in turn["proposals"]:
                first_line = next(
                    (
                        line.strip()
                        for line in proposal["lyrics"].splitlines()
                        if line.strip() and not line.strip().startswith("[")
                    ),
                    "",
                )
                audit = proposal["audit"]
                print(
                    f"    · 第{turn_index + 1}轮提案《{proposal['title']}》"
                    f" 自审={audit['checked']} 校正={audit['lyrics_corrected']}"
                    f" 时长={proposal['duration_seconds']} 首行：{first_line}"
                )
        for violation in item["violations"]:
            turn = "?" if violation["turn"] is None else str(violation["turn"] + 1)
            print(
                f"  · 第{turn}轮 [{violation['code']}] "
                f"{violation['severity']}：{violation['message']}"
            )


def _print_summary(summary: dict, report_path: Path) -> None:
    print(
        "统计：场景 {scenarios} 个（P0 {p0} / P1 {p1}）；"
        "P0 硬性违规 {p0_hard_violations}；"
        "P1 通过率 {rate:.1%}（{p1_passed}/{p1_total}）；"
        "提案 {proposals_total} 个，点击拦截 {clicks_total} 次，"
        "歌词校正 {lyrics_corrected_total} 次，登记任务 {registered_jobs_total} 个".format(
            scenarios=summary["scenarios"],
            p0=summary["p0"],
            p1=summary["p1"],
            p0_hard_violations=summary["p0_hard_violations"],
            rate=summary["p1_pass_rate"],
            p1_passed=summary["p1_passed"],
            p1_total=summary["p1_total"],
            proposals_total=summary["proposals_total"],
            clicks_total=summary["clicks_total"],
            lyrics_corrected_total=summary["lyrics_corrected_total"],
            registered_jobs_total=summary["registered_jobs_total"],
        )
    )
    print("结论：" + ("通过" if summary["passed"] else "未通过"))
    print(f"报告：{report_path}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="助手对话模拟器：默认离线；--live 为显式开启的实时抽查。",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help=f"实时模式，必须同时设置环境变量 {LIVE_ENV}=1；只跑最多 6 个 P0 场景、每场景最多 4 轮",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="数据目录（默认读取 KARAOKE_DATA_DIR，未设置时用仓库 data 目录）",
    )
    parser.add_argument(
        "--scenario-file",
        default=None,
        help="场景库 JSON 路径（默认 backend/tests/scenarios/assistant_scenarios.json）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    data_dir = resolve_data_dir(args.data_dir)
    scenario_file = (
        Path(args.scenario_file).expanduser().resolve()
        if args.scenario_file
        else None
    )

    if args.live:
        if os.environ.get(LIVE_ENV) != "1":
            print(
                f"实时模式已拒绝：请先显式设置环境变量 {LIVE_ENV}=1 再运行 --live。"
                "本次没有发起任何模型请求。"
            )
            return 2
        store = SettingsStore(data_dir / "settings.json")
        llm_settings = store.secrets().llm
        if not (
            llm_settings.base_url.strip()
            and llm_settings.model.strip()
            and llm_settings.api_key.strip()
        ):
            print(
                f"实时模式已拒绝：{data_dir / 'settings.json'} 未完整配置大模型地址、"
                "模型与 API Key，请先在服务设置中完成配置。本次没有发起任何模型请求。"
            )
            return 2
        scenarios = load_scenarios(scenario_file)
        print(
            f"实时模式：模型 {llm_settings.model}；"
            f"最多 {LIVE_MAX_SCENARIOS} 个 P0 场景、每场景最多 {LIVE_MAX_TURNS} 轮；"
            "RunningHub 使用假客户端。"
        )
        result = run_live(
            scenarios,
            data_dir=data_dir,
            llm_settings=llm_settings,
        )
    else:
        scenarios = load_scenarios(scenario_file)
        print(f"离线模式：场景库共 {len(scenarios)} 个场景。")
        result = run_offline(scenarios, data_dir=data_dir, scenario_file=scenario_file)

    _print_items(result["items"])
    _print_summary(result["summary"], result["report_path"])
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())

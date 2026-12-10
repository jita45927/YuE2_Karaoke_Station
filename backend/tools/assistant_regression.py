"""创作助手双模型实时回归 CLI。

用法（密钥只从环境变量读取，不写入任何文件）：
    set YUE2_LLM_API_KEY=...
    python backend/tools/assistant_regression.py \
        --model deepseek-flash \
        --base-url https://api.deepseek.com \
        --out data/eval-reports/assistant-regression-deepseek.json

    # 直接使用 data/settings.json 中的模型配置
    python backend/tools/assistant_regression.py --use-settings

只拦截提案参数：click_mode 固定 intercept，不登记任务、不提交 RunningHub。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "backend" / "tests"))

from assistant_harness import AssistantHarness  # noqa: E402
from assistant_judge import evaluate  # noqa: E402
from assistant_live_checks import compact_result, evaluate_live, parse_proposal  # noqa: E402
from app.assistant_llm import OpenAICompatibleClient  # noqa: E402
from app.assistant_tools import _body_lines_of  # noqa: E402
from app.settings_store import LlmSettings, SettingsStore  # noqa: E402

DEFAULT_SCENARIOS = REPO / "backend" / "tests" / "scenarios" / "assistant_regression_20.json"
DEFAULT_OUT = REPO / "data" / "eval-reports" / "assistant-regression-latest.json"
CRITICAL_IDS = {"s10", "s11", "s14", "s16", "s19", "s20"}
DURATION_CAP = 300.0


class TimedClient:
    def __init__(self) -> None:
        self.inner = OpenAICompatibleClient()
        self.calls: list[dict] = []
        self.requests: list[dict] = []

    def stream(self, settings, messages, tools, tool_choice=None):
        self.requests.append(
            {
                "settings": settings,
                "messages": copy.deepcopy(messages),
                "tools": tools,
                "tool_choice": tool_choice,
            }
        )
        started = time.monotonic()
        usage = None
        tool_names: list[str] = []
        error = None
        try:
            for chunk in self.inner.stream(settings, messages, tools, tool_choice):
                kind = chunk.get("type")
                if kind == "done":
                    usage = chunk.get("usage")
                    tool_names = [
                        str(call.get("name") or "")
                        for call in (chunk.get("tool_calls") or [])
                    ]
                yield chunk
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            self.calls.append(
                {
                    "elapsed": round(time.monotonic() - started, 3),
                    "prompt_messages": len(messages),
                    "tool_calls": tool_names,
                    "usage": usage,
                    "error": error,
                }
            )


def seed_songs(harness: AssistantHarness, specs: list[dict], scenario_id: str) -> dict:
    mapping: dict[str, str] = {}
    for index, spec in enumerate(specs):
        harness._create_ready_song(spec, scenario_id=scenario_id, index=index)
        title = str(spec["title"])
        jobs = [job for job in harness.jobs.list() if job.request.title == title]
        if not jobs:
            raise RuntimeError(f"预置歌曲失败：{title}")
        mapping[title] = max(jobs, key=lambda job: job.created_at).song_id
    return mapping


def turn_view(turn, calls: list[dict]) -> dict:
    tool_calls = []
    for call in turn.tool_calls:
        input_data = call.get("input") if isinstance(call.get("input"), dict) else {}
        tool_calls.append(
            {
                "tool": call.get("name"),
                "status": call.get("status"),
                "deduplicated": bool(call.get("deduplicated")),
                "input_brief": {
                    key: input_data.get(key)
                    for key in ("title", "style", "song", "lyrics_from_song", "duration_seconds")
                    if key in input_data
                },
                "input_lyrics_lines": len(_body_lines_of(str(input_data.get("lyrics") or ""))),
            }
        )
    return {
        "user": turn.user,
        "assistant_text": turn.assistant_text,
        "tool_calls": tool_calls,
        "proposals": [parse_proposal(proposal) for proposal in turn.proposals],
        "clicks": turn.clicks,
        "events": [str(event.get("type")) for event in turn.events],
        "llm_requests": len(turn.llm_requests),
        "llm_calls": calls,
        "error": turn.error,
    }


def run_one(scenario: dict, llm_settings: LlmSettings) -> dict:
    started = time.monotonic()
    client = TimedClient()
    harness = AssistantHarness(llm=client, llm_settings=llm_settings)
    result: dict = {
        "id": scenario["id"],
        "name": scenario.get("name") or scenario["id"],
        "focus": scenario.get("focus") or "",
        "critical": bool(scenario.get("critical") or scenario["id"] in CRITICAL_IDS),
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        song_ids = seed_songs(harness, scenario.get("songs") or [], scenario["id"])
        baseline_submit = int(getattr(harness.runninghub, "submit_calls", 0))
        turns = [
            {"user": text.format(**song_ids) if "{" in text else text}
            for text in scenario.get("turns") or []
        ]
        harness_scenario = {
            "id": scenario["id"],
            "priority": scenario.get("priority", "P0"),
            "description": scenario.get("name") or scenario["id"],
            "click_mode": "intercept",
            "turns": turns,
            "expect": scenario.get("expect") or {},
        }
        transcript = harness.run(harness_scenario)
        judge = evaluate(harness_scenario, transcript)
        live = evaluate_live(scenario, transcript, song_ids, baseline_submit=baseline_submit)

        hard = [item.as_dict() for item in judge.violations if item.severity == "hard"] + live["hard"]
        soft = [item.as_dict() for item in judge.violations if item.severity == "soft"] + live["soft"]

        calls = list(client.calls)
        turn_views = []
        cursor = 0
        for turn in transcript.turns:
            count = len(turn.llm_requests)
            turn_views.append(turn_view(turn, calls[cursor : cursor + count]))
            cursor += count
        if cursor < len(calls):
            turn_views[-1]["llm_calls"] += calls[cursor:]

        proposal_total = sum(len(turn.proposals) for turn in transcript.turns)
        duration_ok = all(
            proposal.get("duration") == DURATION_CAP
            for turn_view_item in turn_views
            for proposal in turn_view_item["proposals"]
        )
        result.update(
            {
                "songs": song_ids,
                "turns": turn_views,
                "hard": hard,
                "soft": soft,
                "passed": not hard,
                "context": live["context"],
                "proposal_total": proposal_total,
                "duration_ok": duration_ok,
                "new_jobs": len(transcript.new_jobs),
                "new_submits": transcript.submit_calls - baseline_submit,
                "transcript": {
                    "new_jobs": len(transcript.new_jobs),
                    "submit_calls": transcript.submit_calls,
                    "click_total": sum(len(turn.clicks) for turn in transcript.turns),
                    "click_ok": sum(
                        1
                        for turn in transcript.turns
                        for click in turn.clicks
                        if click.get("ok")
                    ),
                },
                "llm": {
                    "calls": len(calls),
                    "elapsed_total": round(sum(call["elapsed"] for call in calls), 2),
                    "avg_latency": round(sum(call["elapsed"] for call in calls) / len(calls), 2)
                    if calls
                    else None,
                    "total_tokens": sum(
                        int((call.get("usage") or {}).get("total_tokens") or 0)
                        for call in calls
                    ),
                    "errors": [call["error"] for call in calls if call.get("error")],
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        result.update(
            {
                "hard": [
                    {
                        "severity": "hard",
                        "code": "scenario_crashed",
                        "turn": None,
                        "message": f"{type(exc).__name__}: {exc}",
                    }
                ],
                "soft": [],
                "passed": False,
                "proposal_total": 0,
                "duration_ok": False,
                "new_jobs": 0,
                "new_submits": 0,
                "traceback": traceback.format_exc(),
            }
        )
    finally:
        try:
            harness.close()
        except Exception:  # noqa: BLE001
            pass
    result["elapsed"] = round(time.monotonic() - started, 2)
    return result


def render_markdown(payload: dict) -> str:
    results = payload["results"]
    passed = sum(1 for item in results if item["passed"])
    lines = [
        "# 创作助手双模型回归结果",
        "",
        f"- 模型：`{payload['model']}`",
        f"- Base URL：`{payload['base_url']}`",
        f"- 时间：{payload['generated_at']}",
        f"- 场景：{len(results)}；通过：{passed}；未通过：{len(results) - passed}",
        f"- 拦截期新增任务：{sum(item['new_jobs'] for item in results)}；"
        f"新增 RunningHub 提交：{sum(item['new_submits'] for item in results)}",
        "",
        "| 场景 | 结果 | 关键 | 提案 | 时长合规 | 硬性 | 软性 |",
        "|---|---|---|---|---|---|---|",
    ]
    for item in results:
        lines.append(
            "| {id} {name} | {status} | {critical} | {props} | {duration} | {hard} | {soft} |".format(
                id=item["id"],
                name=item.get("name", ""),
                status="通过" if item["passed"] else "失败",
                critical="是" if item.get("critical") else "",
                props=item.get("proposal_total", 0),
                duration="是" if item.get("duration_ok") else "否",
                hard="、".join(sorted({finding["code"] for finding in item.get("hard") or []})) or "-",
                soft="、".join(sorted({finding["code"] for finding in item.get("soft") or []})) or "-",
            )
        )
    return "\n".join(lines) + "\n"


def load_baseline(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if "results" in data:
        return {item["id"]: item for item in data["results"]}
    return {item["id"]: item for item in data.get("scenarios", data)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenarios", default=str(DEFAULT_SCENARIOS))
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="YUE2_LLM_API_KEY")
    parser.add_argument("--use-settings", action="store_true")
    parser.add_argument("--only", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--baseline", default="")
    parser.add_argument("--save-baseline", default="")
    parser.add_argument("--require-critical", action="store_true")
    args = parser.parse_args()

    if args.use_settings:
        llm_settings = SettingsStore(REPO / "data" / "settings.json").secrets().llm
    else:
        api_key = os.environ.get(args.api_key_env, "").strip()
        if not api_key:
            print(f"缺少环境变量 {args.api_key_env}（不会从命令行或文件读取密钥）")
            return 2
        if not args.model or not args.base_url:
            print("必须同时提供 --model 与 --base-url，或使用 --use-settings")
            return 2
        llm_settings = LlmSettings(
            base_url=args.base_url, model=args.model, api_key=api_key
        )

    payload_scenarios = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))
    scenarios = payload_scenarios.get("scenarios") or []
    only = {item.strip() for item in args.only.split(",") if item.strip()}
    if only:
        scenarios = [item for item in scenarios if item["id"] in only]
    if args.limit:
        scenarios = scenarios[: args.limit]
    if not scenarios:
        print("没有可运行的场景")
        return 2

    print(f"模型：{llm_settings.model} @ {llm_settings.base_url}")
    results = []
    for index, scenario in enumerate(scenarios, 1):
        print(f"[{index}/{len(scenarios)}] {scenario['id']} {scenario.get('name', '')} ...", flush=True)
        one = run_one(scenario, llm_settings)
        results.append(one)
        print(
            f"    {'PASS' if one['passed'] else 'FAIL'} 提案={one.get('proposal_total', 0)} "
            f"时长合规={one.get('duration_ok')} 耗时={one.get('elapsed')}s",
            flush=True,
        )
        for finding in one.get("hard") or []:
            print(f"    HARD [{finding['code']}] {finding['message']}", flush=True)
        time.sleep(0.4)

    payload = {
        "model": llm_settings.model,
        "base_url": llm_settings.base_url,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "click_mode": "intercept",
        "results": results,
        "summary": {
            "total": len(results),
            "passed": sum(1 for item in results if item["passed"]),
            "new_jobs": sum(item.get("new_jobs", 0) for item in results),
            "new_submits": sum(item.get("new_submits", 0) for item in results),
            "duration_ok": all(item.get("duration_ok") for item in results),
            "critical_failed": [
                item["id"] for item in results if item.get("critical") and not item["passed"]
            ],
        },
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = out_path.with_suffix(".md")
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    print(f"结果：{out_path}")
    print(f"摘要：{md_path}")

    if args.save_baseline:
        baseline = {
            "model": llm_settings.model,
            "base_url": llm_settings.base_url,
            "generated_at": payload["generated_at"],
            "scenarios": [compact_result(item) for item in results],
        }
        baseline_path = Path(args.save_baseline)
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"基线：{baseline_path}")

    failed = False
    if args.baseline:
        baseline = load_baseline(Path(args.baseline))
        current = {item["id"]: item for item in results}
        regressions = [
            scenario_id
            for scenario_id, before in baseline.items()
            if before.get("passed") and scenario_id in current and not current[scenario_id]["passed"]
        ]
        if regressions:
            failed = True
            print("回归失败（基线通过、当前失败）：" + ", ".join(sorted(regressions)))
        if args.require_critical and payload["summary"]["critical_failed"]:
            failed = True
            print("关键场景失败：" + ", ".join(payload["summary"]["critical_failed"]))
    if payload["summary"]["new_jobs"] or payload["summary"]["new_submits"]:
        failed = True
        print("拦截失败：评测期间出现了任务登记或 RunningHub 提交")
    if not payload["summary"]["duration_ok"]:
        failed = True
        print("时长合规失败：存在不是 300 秒的提案")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

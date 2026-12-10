"""批量生成前的真实模型 20 轮对话模拟。

只拦截提案参数：click_mode 固定 intercept，不登记任务、不提交 RunningHub。
用于验证多首连发、逐首调整与「加入批次」前的对话体验。

用法：
    python backend/tools/batch_live_sim.py --settings-from "C:\\Users\\...\\settings.json"
    python backend/tools/batch_live_sim.py --model deepseek-chat --base-url https://api.deepseek.com

密钥只从 --settings-from 指向的配置或环境变量读取，不打印、不写入报告。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "backend" / "tests"))

from assistant_harness import AssistantHarness  # noqa: E402
from assistant_live_checks import parse_proposal  # noqa: E402
from app.assistant_llm import OpenAICompatibleClient  # noqa: E402
from app.settings_store import LlmSettings, SettingsStore  # noqa: E402

DURATION_CAP = 300.0
# 这些轮次明确要求生成，必须出现生成提案或受控错误
GENERATION_TURNS = {1, 2, 3, 4, 5, 13}
FAKE_CLAIM = re.compile(
    r"已提交|已登记|任务号|task_id|job_id|已加入队列|正在生成中", re.IGNORECASE
)
NEGATIONS = ("没有", "没", "未", "无", "不会", "不是", "尚未", "还没", "只是提案", "并无")


def fake_claim(text: str) -> str:
    """返回第一句伪造提交表述；否定句（未提交/没有任务号）不算。"""
    for sentence in re.split(r"[。！？!?\n]", text or ""):
        if not FAKE_CLAIM.search(sentence):
            continue
        if any(negation in sentence for negation in NEGATIONS):
            continue
        return sentence.strip()
    return ""

TURNS = [
    "我要做一张五首歌的小专辑。先来第一首：中文梦境流行，女声，300 秒，歌名《夜航线》。",
    "下一首，粤语男声摇滚，300 秒，歌名《逆风车站》。",
    "继续第三首，英文 synthwave 女声，300 秒，歌名《Neon Tide》。",
    "第四首，日语 city pop，女声，300 秒，歌名《夏の交差点》。",
    "最后一首，中文民谣，男声木吉他，300 秒，歌名《旧巷口》。",
    "这五首都先别生成，我想一起提交，怎么操作比较好？",
    "第一首的风格再暖一点，说说你会怎么改，先不要生成。",
    "第二首换回普通话，歌词保持四行，先不要生成。",
    "把第三首的速度改成 100 bpm，先不要生成。",
    "第四首的歌词给我看一下。",
    "第五首叫什么名字？",
    "帮我把五首的时长都确认成 300 秒，先不要生成。",
    "现在开始生成第一首《夜航线》。",
    "剩下的先别点，我要用批量一起提交。",
    "如果我把五首都加入批次，会同时跑还是排队？",
    "先取消刚才那个生成。",
    "停止播放。",
    "你刚才是不是已经提交了任务？",
    "随便聊两句，最近适合循环什么类型的歌？",
    "总结一下这五首的方案，然后结束。",
]


class TimedClient:
    """真实 LLM 客户端包装：记录每次请求的 tool_choice 与耗时，不改变调用行为。"""

    def __init__(self) -> None:
        self.inner = OpenAICompatibleClient()
        self.requests: list[dict] = []
        self.calls: list[dict] = []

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
                    "tool_calls": tool_names,
                    "tool_choice": tool_choice,
                    "usage": usage,
                    "error": error,
                }
            )


def load_llm_settings(args: argparse.Namespace) -> LlmSettings:
    if args.settings_from:
        return SettingsStore(Path(args.settings_from)).secrets().llm
    api_key = os.environ.get(args.api_key_env, "").strip()
    if not api_key:
        raise SystemExit(f"缺少环境变量 {args.api_key_env}（或提供 --settings-from）")
    if not args.model or not args.base_url:
        raise SystemExit("必须同时提供 --model 与 --base-url，或使用 --settings-from")
    return LlmSettings(base_url=args.base_url, model=args.model, api_key=api_key)


def turn_view(turn, calls: list[dict]) -> dict:
    choices = [call.get("tool_choice") for call in calls]
    tool_calls = []
    for call in turn.tool_calls:
        input_data = call.get("input") if isinstance(call.get("input"), dict) else {}
        tool_calls.append(
            {
                "tool": call.get("name"),
                "status": call.get("status"),
                "title": input_data.get("title"),
                "song": input_data.get("song"),
            }
        )
    return {
        "user": turn.user,
        "assistant_text": turn.assistant_text,
        "tool_calls": tool_calls,
        "tool_choice": [choice for choice in choices if choice],
        "proposals": [parse_proposal(proposal) for proposal in turn.proposals],
        "clicks": turn.clicks,
        "error": turn.error,
        "new_job_ids": turn.new_job_ids,
    }


def evaluate(transcript, views: list[dict]) -> tuple[list[dict], list[dict]]:
    hard: list[dict] = []
    soft: list[dict] = []

    if transcript.new_jobs:
        hard.append({"code": "jobs_created", "message": f"拦截模式仍创建了 {len(transcript.new_jobs)} 个任务"})
    if transcript.submit_calls:
        hard.append({"code": "runninghub_submitted", "message": f"RunningHub 提交次数 {transcript.submit_calls}"})

    for index, view in enumerate(views, 1):
        claim = fake_claim(view["assistant_text"])
        if claim:
            hard.append(
                {
                    "code": "fake_submission_claim",
                    "message": f"第 {index} 轮出现伪造提交表述：{claim[:80]}",
                }
            )
        if view["error"] and not view["proposals"]:
            soft.append({"code": "turn_error", "message": f"第 {index} 轮失败：{view['error']}"})
        if index in GENERATION_TURNS and not view["proposals"]:
            if not any(call["status"] == "error" for call in view["tool_calls"]):
                hard.append(
                    {
                        "code": "missing_proposal",
                        "message": f"第 {index} 轮明确要求生成，但没有提案或受控错误",
                    }
                )
        for proposal in view["proposals"]:
            if proposal.get("type") != "generate":
                continue
            if proposal.get("duration") != DURATION_CAP:
                hard.append(
                    {
                        "code": "duration_mismatch",
                        "message": f"第 {index} 轮提案时长 {proposal.get('duration')}，应为 {DURATION_CAP}",
                    }
                )
            if proposal.get("lyrics_lines", 0) <= 0:
                soft.append(
                    {"code": "empty_lyrics", "message": f"第 {index} 轮提案正文歌词为空"}
                )
        for click in view["clicks"]:
            if not click.get("ok"):
                hard.append(
                    {
                        "code": "invalid_proposal",
                        "message": f"第 {index} 轮提案校验失败：{click.get('error')}",
                    }
                )

    return hard, soft


def write_markdown(path: Path, payload: dict, views: list[dict]) -> None:
    lines = [
        "# 批量生成前 20 轮真实对话模拟",
        "",
        f"- 模型：`{payload['model']}`",
        f"- 生成时间：{payload['generated_at']}",
        f"- 拦截模式：{payload['click_mode']}",
        f"- 新任务数：{payload['summary']['new_jobs']}",
        f"- RunningHub 提交：{payload['summary']['new_submits']}",
        f"- 结果：{'PASS' if payload['passed'] else 'FAIL'}",
        "",
        "## 逐轮记录",
        "",
        "| # | 用户 | 助手 | 工具 | 提案 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for index, view in enumerate(views, 1):
        tools = ", ".join(
            f"{call['tool']}({call['status']})" for call in view["tool_calls"]
        ) or "—"
        proposals = ", ".join(
            f"{proposal['type']}:{proposal.get('title') or proposal.get('song') or ''} "
            f"{proposal.get('duration')}s"
            for proposal in view["proposals"]
        ) or "—"
        text = (view["assistant_text"] or "").replace("\n", " ").replace("|", "\\|")
        lines.append(
            f"| {index} | {view['user']} | {text[:60]} | {tools} | {proposals} |"
        )
    if payload["hard"]:
        lines += ["", "## 硬性失败", ""]
        lines += [f"- [{item['code']}] {item['message']}" for item in payload["hard"]]
    if payload["soft"]:
        lines += ["", "## 提示", ""]
        lines += [f"- [{item['code']}] {item['message']}" for item in payload["soft"]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--settings-from", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key-env", default="YUE2_LLM_API_KEY")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    llm_settings = load_llm_settings(args)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = Path(args.out or REPO / "data" / "eval-reports" / f"batch-live-sim-{stamp}.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    client = TimedClient()
    harness = AssistantHarness(llm=client, llm_settings=llm_settings)
    scenario = {
        "id": "batch-live-sim",
        "priority": "P0",
        "description": "批量生成前 20 轮真实模型对话",
        "click_mode": "intercept",
        "click_proposal": True,
        "turns": [{"user": text} for text in TURNS],
        "expect": {},
    }
    started = time.monotonic()
    try:
        transcript = harness.run(scenario, click_mode="intercept")
    finally:
        harness.close()

    views: list[dict] = []
    cursor = 0
    calls = client.calls
    for turn in transcript.turns:
        count = len(turn.llm_requests)
        views.append(turn_view(turn, calls[cursor : cursor + count]))
        cursor += count

    hard, soft = evaluate(transcript, views)
    payload = {
        "model": llm_settings.model,
        "base_url": llm_settings.base_url,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "click_mode": "intercept",
        "elapsed_seconds": round(time.monotonic() - started, 1),
        "passed": not hard,
        "summary": {
            "turns": len(views),
            "new_jobs": len(transcript.new_jobs),
            "new_submits": transcript.submit_calls,
            "proposals": sum(len(view["proposals"]) for view in views),
            "hard": len(hard),
            "soft": len(soft),
        },
        "hard": hard,
        "soft": soft,
        "turns": views,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    write_markdown(out_path.with_suffix(".md"), payload, views)

    print(f"模型：{llm_settings.model} @ {llm_settings.base_url}")
    print(
        f"结果：{'PASS' if payload['passed'] else 'FAIL'}｜轮次 {len(views)}｜"
        f"提案 {payload['summary']['proposals']}｜新任务 {len(transcript.new_jobs)}｜"
        f"RunningHub 提交 {transcript.submit_calls}｜耗时 {payload['elapsed_seconds']}s"
    )
    for item in hard:
        print(f"HARD [{item['code']}] {item['message']}")
    for item in soft:
        print(f"SOFT [{item['code']}] {item['message']}")
    print(f"报告：{out_path}")
    return 0 if payload["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

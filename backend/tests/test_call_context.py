"""Dynamic Bailian ASR conversation context wired through `CallTurns`, `SpeechServices`,
and `Calls`."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from pipecat.frames.frames import EndFrame, InterruptionFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.workers.runner import WorkerRunner

from eidolon.bailian import (
    MAX_CONTEXT_TURN_CHARS,
    MAX_CONTEXT_TURNS,
    BailianSTTService,
    ContextTurn,
    format_context,
)
from eidolon.call import (
    BAILIAN_FOLLOW_ON_TIMEOUT,
    SONIOX_FOLLOW_ON_TIMEOUT,
    Call,
    CallTurns,
    SpeechServices,
    context_turn_from_reply,
    recent_context_turns,
)
from eidolon.call_outcome import CallLimits, CallOutcome
from eidolon.config import DEFAULT_BAILIAN_STT_MODEL, Settings, SttKey
from eidolon.data_access import Database
from eidolon.engine import MAX_INPUT_LENGTH
from eidolon.own_keys import BroughtKeys
from eidolon.reply_format import Segment
from eidolon.store import Message, Store, add_turn
from tests.browser import Browser
from tests.conftest import ClientFactory, store_in
from tests.fakes import FakeDashScope, FakeLLM, FakeSpeech, build_faked
from tests.test_call_turns import (
    INTERRUPTED_REPLY,
    INTERRUPTING,
    SLOW_REPLY,
    one_by_one,
    run_one_by_one,
    run_script,
    spoken,
    wait_done,
    wait_frame,
    wait_spoken,
)
from tests.test_text_turn import send_turn, start_conversation

NOW = datetime(2026, 9, 25, 12, 30, tzinfo=UTC)
KEY = "sk-dashscope-context"


def _user_msg(id: int, text: str | None) -> Message:
    return Message(id, "user", text, None, None, "2026-09-25T12:00:00Z")


def _char_msg(id: int, ja: str | None, zh: str | None) -> Message:
    return Message(id, "character", None, ja, zh, "2026-09-25T12:00:01Z")


def test_context_turn_from_reply_strips_cues_and_handles_missing_reply():
    reply = _char_msg(
        2,
        "[shyly] <whisper>内緒だよ</whisper>、\n ほわっ！",
        "  悄悄告诉你，\n  哇！ ",
    )

    assert context_turn_from_reply("  明天去  公园  ", reply) == ContextTurn(
        "明天去 公园", "悄悄告诉你， 哇！ 内緒だよ、 ほわっ！"
    )
    assert context_turn_from_reply("   ", reply) is None
    assert context_turn_from_reply("在吗", None) == ContextTurn("在吗", "")


def test_context_turn_from_reply_balances_zh_and_ja_under_400_chars():
    both_long = context_turn_from_reply("u" * 40, _char_msg(1, "日" * 260, "中" * 260))
    assert both_long is not None
    zh_part, ja_part = both_long.assistant.split(" ")
    assert len(both_long.user) + len(both_long.assistant) == MAX_CONTEXT_TURN_CHARS
    assert abs(len(zh_part) - len(ja_part)) <= 1

    short_zh = context_turn_from_reply("u" * 40, _char_msg(2, "日" * 400, "中" * 30))
    assert short_zh is not None
    assert short_zh.assistant.startswith("中" * 30 + " ")
    assert len(short_zh.user) + len(short_zh.assistant) == MAX_CONTEXT_TURN_CHARS

    short_ja = context_turn_from_reply("u" * 40, _char_msg(3, "日" * 30, "中" * 400))
    assert short_ja is not None
    assert short_ja.assistant.endswith(" " + "日" * 30)
    assert len(short_ja.user) + len(short_ja.assistant) == MAX_CONTEXT_TURN_CHARS

    all_long = context_turn_from_reply("u" * 300, _char_msg(4, "日" * 200, "中" * 200))
    assert all_long is not None
    [user_entry, assistant_entry] = format_context([all_long])
    user_text = user_entry["content"][0]["text"]
    assistant_text = assistant_entry["content"][0]["text"]
    assert len(user_text) == 200
    assert len(assistant_text) == 200
    assert "中" in assistant_text and "日" in assistant_text


def test_recent_context_turns_pairs_chronologically_skips_orphans_and_trims_to_five():
    messages = [
        _char_msg(1, "孤立开场", "孤立开场"),
        _user_msg(2, "   "),
        _char_msg(3, "ignored", "ignored"),
        _user_msg(4, "turn 1"),
        _char_msg(5, "[happy] いち", "一"),
        _char_msg(6, "extra orphan", "多余孤立"),
        _user_msg(7, "turn 2"),
        _user_msg(8, "turn 3"),
        _char_msg(9, "さん", "三"),
        _user_msg(10, "turn 4"),
        _char_msg(11, "よん", "四"),
        _user_msg(12, "turn 5"),
        _char_msg(13, "ご", "五"),
        _user_msg(14, "turn 6"),
        _char_msg(15, "<whisper>ろく</whisper>", "六"),
    ]

    assert recent_context_turns(messages) == (
        ContextTurn("turn 2", ""),
        ContextTurn("turn 3", "三 さん"),
        ContextTurn("turn 4", "四 よん"),
        ContextTurn("turn 5", "五 ご"),
        ContextTurn("turn 6", "六 ろく"),
    )


async def test_call_turns_remembers_recorded_turns_stripped_and_skips_rejected_or_dropped(
    make_client: ClientFactory, settings: Settings
):
    client = make_client(FakeLLM())
    conversation_id = await start_conversation(client, "mano")
    remembered: list[ContextTurn] = []

    llm = FakeLLM(
        ["  "],
        ["<ja>[shyly] <whisper>ほわっ</whisper>、おはよう！</ja><zh>哇，早上好！</zh>"],
        SLOW_REPLY,
        ["<ja>うん！</ja><zh>嗯！</zh>"],
        INTERRUPTED_REPLY,
    )
    backend = build_faked(settings, llm, clock=lambda: NOW)
    try:
        conversation = await backend.store.get_conversation(conversation_id)
        assert conversation is not None
        admission = await backend.admissions.call(conversation.user_id, "mano", BroughtKeys())
        call = Call(conversation, backend.characters["mano"], admission.llms, False, "standard")
        outcome = CallOutcome(
            admission, CallLimits(), backend.clock,
            partial(backend.happenings.call_ended, conversation.id, conversation.user_id, "mano"),
        )
        turns = CallTurns(
            backend.engine, backend.store, call, outcome, SONIOX_FOLLOW_ON_TIMEOUT,
            remember=remembered.append,
        )
        turns.connected()

        too_long = "啊" * (MAX_INPUT_LENGTH + 1)
        await run_test(turns, frames_to_send=[spoken("  ")])
        assert remembered == []

        turns1 = CallTurns(
            backend.engine, backend.store, call, outcome, SONIOX_FOLLOW_ON_TIMEOUT,
            remember=remembered.append,
        )
        turns1.connected()
        await run_one_by_one(
            turns1,
            one_by_one(spoken(too_long), spoken("失败句"), spoken("早上好")),
        )
        assert remembered == [ContextTurn("早上好", "哇，早上好！ ほわっ、おはよう！")]

        turns2 = CallTurns(
            backend.engine, backend.store, call, outcome, SONIOX_FOLLOW_ON_TIMEOUT,
            remember=remembered.append,
        )
        turns2.connected()
        await run_script(
            turns2,
            [
                spoken("前一句"), wait_spoken("ほわっ"),
                InterruptionFrame(), wait_frame(InterruptionFrame), spoken("后一句"),
                wait_done(),
            ],
        )
        assert remembered[-1] == ContextTurn("前一句 后一句", "嗯！ うん！")

        turns3 = CallTurns(
            backend.engine, backend.store, call, outcome, SONIOX_FOLLOW_ON_TIMEOUT,
            remember=remembered.append,
        )
        turns3.connected()
        await run_script(turns3, [spoken("说到一半"), *INTERRUPTING, wait_done()])
        assert remembered[-1] == ContextTurn("说到一半", "哇 ほわっ")
        assert len(remembered) == 3
        await outcome.settle()
    finally:
        await backend.aclose()


async def test_speech_services_and_call_turns_seed_history_and_push_continue_task(
    make_client: ClientFactory, settings: Settings, dashscope: FakeDashScope
):
    dashscope.keys[KEY] = "beijing"
    pre_llm = FakeLLM(["<ja>[happy] 祺元プロジェクトですね！</ja><zh>是祺元项目对吧！</zh>"])
    client = make_client(pre_llm)
    conversation_id = await start_conversation(client, "mano")
    events = await send_turn(client, conversation_id, "待会儿聊祺元项目")
    assert events[-1]["type"] == "done"

    call_llm = FakeLLM(["<ja><whisper>了解です</whisper></ja><zh>明白啦</zh>"])
    backend = build_faked(settings, call_llm, clock=lambda: NOW)
    try:
        conversation = await backend.store.get_conversation(conversation_id)
        assert conversation is not None
        stored = await backend.store.recent_messages(conversation.id, MAX_CONTEXT_TURNS * 4)
        initial_context = recent_context_turns(stored)
        assert initial_context == (
            ContextTurn("待会儿聊祺元项目", "是祺元项目对吧！ 祺元プロジェクトですね！"),
        )

        speech = SpeechServices(DEFAULT_BAILIAN_STT_MODEL)
        hearing = speech.stt(
            SttKey("bailian", KEY, "beijing"), own=False, context=initial_context
        )
        assert isinstance(hearing.stt, BailianSTTService)
        assert hearing.follow_on_timeout == BAILIAN_FOLLOW_ON_TIMEOUT
        assert hearing.remember is not None

        admission = await backend.admissions.call(conversation.user_id, "mano", BroughtKeys())
        call = Call(conversation, backend.characters["mano"], admission.llms, False, "standard")
        outcome = CallOutcome(
            admission, CallLimits(), backend.clock,
            partial(backend.happenings.call_ended, conversation.id, conversation.user_id, "mano"),
        )
        turns = CallTurns(
            backend.engine, backend.store, call, outcome, hearing.follow_on_timeout,
            remember=hearing.remember,
        )
        turns.connected()

        connected = asyncio.Event()

        @hearing.stt.event_handler("on_connected")
        async def on_connected(_service: BailianSTTService) -> None:
            connected.set()

        stt_worker = PipelineWorker(
            Pipeline([hearing.stt]), cancel_on_idle_timeout=False, enable_rtvi=False
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(stt_worker)

        async def drive() -> None:
            try:
                await asyncio.wait_for(connected.wait(), timeout=5)
                await run_one_by_one(turns, one_by_one(spoken("把报告发给洛柯")))
                await dashscope.tasks[0].wait_continue_tasks(1)
            finally:
                await stt_worker.queue_frame(EndFrame())

        await asyncio.gather(runner.run(), drive())
        await outcome.settle()
    finally:
        await backend.aclose()

    [task] = dashscope.tasks
    expected_initial = [
        ContextTurn("待会儿聊祺元项目", "是祺元项目对吧！ 祺元プロジェクトですね！")
    ]
    assert task.run_task["payload"]["input"]["context"] == format_context(expected_initial)
    assert len(task.continue_tasks) == 1
    assert task.continue_tasks[0]["header"]["task_id"] == task.run_task["header"]["task_id"]
    assert task.continue_tasks[0]["payload"]["input"]["context"] == format_context([
        *expected_initial,
        ContextTurn("把报告发给洛柯", "明白啦 了解です"),
    ])


async def test_fresh_conversation_omits_context_and_soniox_and_3_1_have_no_remember(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    speech = SpeechServices(DEFAULT_BAILIAN_STT_MODEL)

    bailian = speech.stt(SttKey("bailian", KEY, "beijing"), own=False, context=())
    await run_test(bailian.stt, frames_to_send=[SleepFrame(0.3)])
    [task] = dashscope.tasks
    assert "context" not in task.run_task["payload"]["input"]

    soniox = speech.stt(SttKey("soniox", "soniox-key"), own=False)
    assert soniox.remember is None

    bailian_3_1 = SpeechServices("qwen-audio-3.1-asr-flash-streaming").stt(
        SttKey("bailian", KEY, "beijing"), own=False, context=()
    )
    assert bailian_3_1.remember is None


async def test_store_recent_messages_returns_latest_in_chronological_order(tmp_path: Path):
    db = Database(tmp_path / "recent.db")
    try:
        store = Store(db)
        user = await store.create_user("p")
        conversation = await store.create_conversation(user.id, "mano")
        for i in range(1, 5):
            await db.write(add_turn, conversation.id, f"u{i}", [Segment(f"ja{i}", f"zh{i}")])

        latest_four = await store.recent_messages(conversation.id, 4)
        assert [(m.role, m.text, m.ja) for m in latest_four] == [
            ("user", "u3", None),
            ("character", None, "ja3"),
            ("user", "u4", None),
            ("character", None, "ja4"),
        ]

        latest_three = await store.recent_messages(conversation.id, 3)
        assert [(m.role, m.text, m.ja) for m in latest_three] == [
            ("character", None, "ja3"),
            ("user", "u4", None),
            ("character", None, "ja4"),
        ]

        all_messages = await store.recent_messages(conversation.id, 20)
        assert len(all_messages) == 8
        assert [m.id for m in all_messages] == sorted(m.id for m in all_messages)
    finally:
        await db.close()


async def test_calls_start_seeds_initial_context_for_bailian_only(
    make_client: ClientFactory, settings: Settings, speech: FakeSpeech, browser: Browser
):
    bailian_settings = replace(
        settings, stt_provider="bailian", dashscope_api_key=KEY, soniox_api_key=None
    )
    llm = FakeLLM(["<ja>[shyly] ほわっ</ja><zh>哇</zh>"])
    client = make_client(llm, settings=bailian_settings)

    with_history = await start_conversation(client, "mano")
    events = await send_turn(client, with_history, "先聊一句")
    assert events[-1]["type"] == "done"
    assert (await browser.call(client, conversation_id=with_history)).status_code == 200
    assert speech.contexts[-1] == (ContextTurn("先聊一句", "哇 ほわっ"),)

    fresh = await start_conversation(client, "kogane")
    assert (await browser.call(client, conversation_id=fresh)).status_code == 200
    assert speech.contexts[-1] == ()

    soniox_client = make_client(FakeLLM(["<ja>はい</ja><zh>好的</zh>"]))
    soniox_conv = await start_conversation(soniox_client, "mano")
    events = await send_turn(soniox_client, soniox_conv, "你好")
    assert events[-1]["type"] == "done"
    assert (await browser.call(soniox_client, conversation_id=soniox_conv)).status_code == 200
    assert speech.contexts[-1] == ()
    async with store_in(settings.database_path) as store:
        assert len(await store.list_messages(soniox_conv)) == 2

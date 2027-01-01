"""Speech recognition on Alibaba Cloud Model Studio (阿里云百炼), against a fake DashScope
over a real WebSocket: the frames the service sends on as it hears the user, the audio it
sends DashScope, the region a key is found in, and the failures that leave it unusable."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence

import pytest
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    ProposedUserStartedSpeakingFrame,
    ProposedUserStoppedSpeakingFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.tests.utils import SleepFrame, run_test
from pipecat.workers.runner import WorkerRunner

import eidolon.bailian
from eidolon.bailian import (
    BailianCheckFailed,
    BailianSTTService,
    ContextTurn,
    find_region,
    format_context,
)
from eidolon.config import DEFAULT_BAILIAN_STT_MODEL, BailianRegion
from tests.fakes import FakeDashScope, sentence

KEY = "sk-dashscope"

HEARD = (
    ProposedUserStartedSpeakingFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    ProposedUserStoppedSpeakingFrame,
)


def service(dashscope: FakeDashScope, region: BailianRegion | None = None) -> BailianSTTService:
    """The service on `KEY`, connecting to `dashscope` (see the fixture)."""
    return BailianSTTService(api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region=region)


async def hear(
    stt: BailianSTTService, frames: Sequence[Frame] = (), sample_rate: int = 16000
) -> tuple[list[Frame], list[ErrorFrame]]:
    """Run the service until DashScope has said all it is to say; returns the frames it
    sent on that tell what it heard, and the errors it reported."""
    down, up = await run_test(
        stt,
        frames_to_send=[*frames, SleepFrame(0.3)],
        pipeline_params=PipelineParams(audio_in_sample_rate=sample_rate),
    )
    return [f for f in down if isinstance(f, HEARD)], [f for f in up if isinstance(f, ErrorFrame)]


def described(frames: Sequence[Frame]) -> list[tuple[str, str | None]]:
    return [(type(f).__name__, getattr(f, "text", None)) for f in frames]


def audio(milliseconds: int, sample_rate: int = 16000) -> InputAudioRawFrame:
    samples = sample_rate * milliseconds // 1000
    return InputAudioRawFrame(b"\x01\x00" * samples, sample_rate, 1)


async def test_the_first_words_heard_start_an_utterance_and_its_sentence_ends_it(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    dashscope.sentences = [
        sentence("", sentence_begin=True),  # DashScope heard a voice, but no words yet
        sentence("现"),
        sentence("", sentence_id=0, heartbeat=True),
        sentence("现在"),
        sentence("现在好。", end=True),
    ]

    heard, errors = await hear(service(dashscope))

    assert described(heard) == [
        ("ProposedUserStartedSpeakingFrame", None),
        ("InterimTranscriptionFrame", "现"),
        ("InterimTranscriptionFrame", "现在"),
        ("TranscriptionFrame", "现在好。"),
        ("ProposedUserStoppedSpeakingFrame", None),
    ]
    assert errors == []


async def test_each_sentence_of_an_utterance_is_a_transcription_of_its_own(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    dashscope.sentences = [
        sentence("晚上好", sentence_id=1),
        sentence("晚上好。", end=True, sentence_id=1),
        sentence("", sentence_id=2, sentence_begin=True),
        sentence("聞こえて", sentence_id=2),
        sentence("聞こえてますか？", end=True, sentence_id=2),
    ]

    heard, _ = await hear(service(dashscope))

    assert [type(f) for f in heard] == [*HEARD, *HEARD]
    assert [f.text for f in heard if isinstance(f, TranscriptionFrame)] == [
        "晚上好。", "聞こえてますか？"
    ]


async def test_a_sentence_ending_with_words_never_heard_before_starts_and_ends_an_utterance(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    dashscope.sentences = [sentence("", sentence_begin=True), sentence("嗯。", end=True)]

    heard, _ = await hear(service(dashscope))

    assert described(heard) == [
        ("ProposedUserStartedSpeakingFrame", None),
        ("TranscriptionFrame", "嗯。"),
        ("ProposedUserStoppedSpeakingFrame", None),
    ]


async def test_a_sentence_without_words_is_no_utterance(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"
    dashscope.sentences = [  # a cough, as far-field recognition hears one
        sentence("", sentence_begin=True),
        sentence("", end=True, stash={"sentence_id": 2, "text": "", "begin_time": -1}),
        sentence("", sentence_id=0, heartbeat=True),
        sentence(" 。", end=True),
    ]

    heard, errors = await hear(service(dashscope))

    assert heard == []
    assert errors == []


async def test_words_that_come_to_nothing_end_the_utterance_without_a_transcription(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    dashscope.sentences = [sentence("嗯"), sentence("。", end=True)]

    heard, _ = await hear(service(dashscope))

    assert described(heard) == [
        ("ProposedUserStartedSpeakingFrame", None),
        ("InterimTranscriptionFrame", "嗯"),
        ("ProposedUserStoppedSpeakingFrame", None),
    ]


async def test_the_task_asks_for_the_measured_recognition_and_is_finished_at_the_end(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"

    await hear(service(dashscope))

    [task] = dashscope.tasks
    assert task.run_task["header"]["action"] == "run-task"
    assert task.run_task["header"]["streaming"] == "duplex"
    payload = task.run_task["payload"]
    assert payload["model"] == DEFAULT_BAILIAN_STT_MODEL
    assert (payload["task_group"], payload["task"], payload["function"]) == (
        "audio", "asr", "recognition"
    )
    assert payload["parameters"] == {
        "format": "pcm",
        "sample_rate": 16000,
        "vad_model": "near_meeting_16k",
        "language_hints": ["zh", "ja"],
        "heartbeat": True,
        "intermediate_result_enabled": True,
    }
    assert task.finished


async def test_the_3_1_model_does_not_ask_for_4_only_intermediate_result_parameter(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"

    await hear(BailianSTTService(
        api_key=KEY, model="qwen-audio-3.1-asr-flash-streaming", region=None
    ))

    [task] = dashscope.tasks
    payload = task.run_task["payload"]
    assert payload["model"] == "qwen-audio-3.1-asr-flash-streaming"
    assert "intermediate_result_enabled" not in payload["parameters"]
    assert task.finished


async def test_audio_reaches_dashscope_in_packets_of_100_ms(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"

    await hear(service(dashscope), [audio(20) for _ in range(12)])

    [task] = dashscope.tasks
    assert [len(packet) for packet in task.audio] == [3200, 3200, 1280]  # the rest, at the end


async def test_audio_is_resampled_to_16_khz(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"

    await hear(service(dashscope), [audio(20, 48000) for _ in range(50)], sample_rate=48000)

    [task] = dashscope.tasks
    sent = sum(len(packet) for packet in task.audio)
    assert 30000 <= sent <= 32000  # one second at 16 kHz, less what the resampler holds back
    assert all(len(packet) == 3200 for packet in task.audio[:-1])


async def test_silence_is_sent_while_no_audio_comes(
    dashscope: FakeDashScope, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(eidolon.bailian, "KEEPALIVE_TIMEOUT", 0.1)
    dashscope.keys[KEY] = "beijing"

    await hear(service(dashscope), [SleepFrame(0.5)])

    [task] = dashscope.tasks
    assert len(task.audio) >= 2
    assert all(packet == bytes(3200) for packet in task.audio)


async def test_a_key_refused_in_beijing_is_tried_in_singapore(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "singapore"
    dashscope.sentences = [sentence("你好。", end=True)]

    heard, errors = await hear(stt := service(dashscope))

    assert dashscope.handshakes == ["beijing", "singapore"]
    assert [task.region for task in dashscope.tasks] == ["singapore"]
    assert [f.text for f in heard if isinstance(f, TranscriptionFrame)] == ["你好。"]
    assert errors == []
    assert stt.is_usable


async def test_a_key_whose_region_is_known_goes_straight_there(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "singapore"

    await hear(service(dashscope, region="singapore"))

    assert dashscope.handshakes == ["singapore"]


async def test_a_key_refused_in_both_regions_leaves_the_service_unusable(
    dashscope: FakeDashScope,
):
    heard, errors = await hear(stt := service(dashscope))

    assert dashscope.handshakes == ["beijing", "singapore"]
    assert heard == []
    assert errors and "401" in errors[-1].error
    assert not stt.is_usable


async def test_dashscope_down_as_the_call_starts_leaves_the_service_unusable(
    dashscope: FakeDashScope,
):
    dashscope.down = True

    _, errors = await hear(stt := service(dashscope))

    assert errors
    assert not stt.is_usable


async def test_a_task_is_told_to_finish_when_the_call_is_cut_short(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"

    await run_test(
        service(dashscope), frames_to_send=[SleepFrame(0.2), CancelFrame()], send_end_frame=False
    )

    [task] = dashscope.tasks
    assert task.finished


async def test_a_failed_task_leaves_the_service_unusable(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"
    dashscope.failure = ("CLIENT_ERROR", "request timeout after 23 seconds.")

    _, errors = await hear(stt := service(dashscope))

    assert errors and "request timeout after 23 seconds." in errors[-1].error
    assert not stt.is_usable


async def test_a_model_not_enabled_leaves_the_service_unusable(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"
    dashscope.not_enabled.add(DEFAULT_BAILIAN_STT_MODEL)

    _, errors = await hear(stt := service(dashscope))

    assert errors and DEFAULT_BAILIAN_STT_MODEL in errors[-1].error
    assert not stt.is_usable


# Trying a key, as the server starts with the deployer's: a task started and finished,
# with no audio sent, says the key works there and the model is enabled.


@pytest.mark.parametrize("region", ["beijing", "singapore"])
async def test_a_key_is_found_in_its_region(dashscope: FakeDashScope, region: str):
    dashscope.keys[KEY] = region  # pyright: ignore[reportArgumentType]

    found = await find_region(KEY, DEFAULT_BAILIAN_STT_MODEL, )

    assert found == region
    [task] = dashscope.tasks
    assert task.finished and task.audio == []


async def test_a_key_refused_in_both_regions_is_no_key(dashscope: FakeDashScope):
    with pytest.raises(BailianCheckFailed, match="北京、新加坡") as caught:
        await find_region(KEY, DEFAULT_BAILIAN_STT_MODEL, )

    assert "401" in str(caught.value)
    assert dashscope.tasks == []


async def test_a_model_not_enabled_says_where_to_enable_it(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "singapore"
    dashscope.not_enabled.add(DEFAULT_BAILIAN_STT_MODEL)

    with pytest.raises(BailianCheckFailed) as caught:
        await find_region(KEY, DEFAULT_BAILIAN_STT_MODEL, )

    assert f"去阿里云百炼控制台开通 {DEFAULT_BAILIAN_STT_MODEL}" in str(caught.value)
    assert "ModelNotFound" in str(caught.value)


async def test_dashscope_down_is_said_so(dashscope: FakeDashScope):
    dashscope.down = True

    with pytest.raises(BailianCheckFailed, match="连不上阿里云百炼"):
        await find_region(KEY, DEFAULT_BAILIAN_STT_MODEL)


async def run_connected(
    stt: BailianSTTService, action: Callable[[BailianSTTService, asyncio.Event], Awaitable[None]]
) -> None:
    connected = asyncio.Event()

    @stt.event_handler("on_connected")
    async def on_connected(_service: BailianSTTService) -> None:
        connected.set()

    worker = PipelineWorker(Pipeline([stt]), cancel_on_idle_timeout=False, enable_rtvi=False)
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    async def drive() -> None:
        try:
            await asyncio.wait_for(connected.wait(), timeout=5)
            await action(stt, connected)
        finally:
            await worker.queue_frame(EndFrame())

    await asyncio.gather(runner.run(), drive())


def test_format_context_caps_turns_enforces_400_chars_and_skips_empty_users():
    turns = [
        ContextTurn("  turn 1  ", "  reply 1  "),
        ContextTurn("   ", "ignored reply"),
        ContextTurn("turn 2", "reply 2"),
        ContextTurn("turn 3", ""),
        ContextTurn("u" * 450, ""),
        ContextTurn("x" * 350, "y" * 250),
        ContextTurn("a" * 350, "b" * 100),
    ]

    formatted = format_context(turns)

    assert formatted == [
        {"role": "user", "content": [{"type": "input_text", "text": "turn 2"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "reply 2"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "turn 3"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "u" * 400}]},
        {"role": "user", "content": [{"type": "input_text", "text": "x" * 200}]},
        {"role": "assistant", "content": [{"type": "text", "text": "y" * 200}]},
        {"role": "user", "content": [{"type": "input_text", "text": "a" * 300}]},
        {"role": "assistant", "content": [{"type": "text", "text": "b" * 100}]},
    ]


async def test_initial_context_is_sent_in_run_task_for_4_asr_and_omitted_when_empty(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    initial = [ContextTurn("请把报告发给洛柯", "好的，下周上线璇枢系统")]

    await hear(BailianSTTService(
        api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing", context=initial
    ))
    await hear(BailianSTTService(
        api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing",
        context=[ContextTurn("   ", "ignored")],
    ))

    seeded, empty = dashscope.tasks
    assert seeded.run_task["payload"]["input"] == {"context": format_context(initial)}
    assert "context" not in empty.run_task["payload"]["input"]
    assert empty.run_task["payload"]["input"] == {}


async def test_the_3_1_model_ignores_initial_and_mid_call_context(dashscope: FakeDashScope):
    dashscope.keys[KEY] = "beijing"
    stt = BailianSTTService(
        api_key=KEY,
        model="qwen-audio-3.1-asr-flash-streaming",
        region="beijing",
        context=[ContextTurn("早安", "早上好")],
    )

    async def push(service: BailianSTTService, _connected: asyncio.Event) -> None:
        service.add_context(ContextTurn("你好", "你好呀"))
        await asyncio.sleep(0)

    await run_connected(stt, push)

    [task] = dashscope.tasks
    assert "context" not in task.run_task["payload"]["input"]
    assert task.continue_tasks == []


async def test_add_context_sends_continue_task_with_sliding_window_and_matching_task_id(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    initial = [ContextTurn(f"u{i}", f"a{i}") for i in range(1, 5)]
    stt = BailianSTTService(
        api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing", context=initial
    )

    async def push(service: BailianSTTService, _connected: asyncio.Event) -> None:
        service.add_context(ContextTurn("   ", "ignored"))
        service.add_context(ContextTurn("u5", "a5"))
        await dashscope.tasks[0].wait_continue_tasks(1)
        service.add_context(ContextTurn("u6", "a6"))
        await dashscope.tasks[0].wait_continue_tasks(2)

    await run_connected(stt, push)

    [task] = dashscope.tasks
    task_id = task.run_task["header"]["task_id"]
    assert len(task.continue_tasks) == 2
    first, second = task.continue_tasks
    assert first["header"] == {
        "action": "continue-task", "task_id": task_id, "streaming": "duplex"
    }
    assert first["payload"]["input"]["context"] == format_context(
        [*initial, ContextTurn("u5", "a5")]
    )
    assert second["header"]["task_id"] == task_id
    assert second["payload"]["input"]["context"] == format_context(
        [ContextTurn(f"u{i}", f"a{i}") for i in range(2, 7)]
    )


async def test_reconnect_resends_latest_updated_context_in_new_run_task(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    t1, t2 = ContextTurn("说到祺元项目", "记住了"), ContextTurn("发给洛柯", "好的")
    stt = BailianSTTService(
        api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing", context=[t1]
    )

    async def reconnect_after_update(service: BailianSTTService, connected: asyncio.Event) -> None:
        service.add_context(t2)
        await dashscope.tasks[0].wait_continue_tasks(1)
        connected.clear()
        assert service._websocket is not None
        await service._websocket.close()
        await asyncio.wait_for(connected.wait(), timeout=5)

    await run_connected(stt, reconnect_after_update)

    assert len(dashscope.tasks) == 2
    first_task, second_task = dashscope.tasks
    assert first_task.run_task["payload"]["input"]["context"] == format_context([t1])
    assert second_task.run_task["payload"]["input"]["context"] == format_context([t1, t2])


async def test_add_context_during_reconnect_handshake_flushes_latest_window(
    dashscope: FakeDashScope,
):
    dashscope.keys[KEY] = "beijing"
    t1 = ContextTurn("说到祺元项目", "记住了")
    t2 = ContextTurn("发给洛柯", "好的")
    t3 = ContextTurn("下周上线璇枢系统", "收到")
    stt = BailianSTTService(
        api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing", context=[t1]
    )
    second_handshake_started = asyncio.Event()
    release_handshake = asyncio.Event()

    async def hold_second_handshake(_task) -> None:
        if len(dashscope.tasks) == 2:
            second_handshake_started.set()
            await release_handshake.wait()

    dashscope.on_run_task = hold_second_handshake

    async def update_mid_reconnect(service: BailianSTTService, _connected: asyncio.Event) -> None:
        reconnect = asyncio.create_task(service._do_reconnect())
        await asyncio.wait_for(second_handshake_started.wait(), timeout=5)
        service.add_context(t2)
        service.add_context(t3)
        release_handshake.set()
        await asyncio.wait_for(reconnect, timeout=5)
        await dashscope.tasks[1].wait_continue_tasks(1)

    await run_connected(stt, update_mid_reconnect)

    assert len(dashscope.tasks) == 2
    first_task, second_task = dashscope.tasks
    assert first_task.run_task["payload"]["input"]["context"] == format_context([t1])
    assert second_task.run_task["payload"]["input"]["context"] == format_context([t1])
    assert len(second_task.continue_tasks) == 1
    assert second_task.continue_tasks[0]["header"]["task_id"] == (
        second_task.run_task["header"]["task_id"]
    )
    assert second_task.continue_tasks[0]["payload"]["input"]["context"] == format_context(
        [t1, t2, t3]
    )


async def test_add_context_send_failure_does_not_fail_service(
    dashscope: FakeDashScope, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    dashscope.keys[KEY] = "beijing"
    stt = BailianSTTService(api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing")
    failed = asyncio.Event()

    async def trigger_failure(service: BailianSTTService, _connected: asyncio.Event) -> None:
        ws = service._websocket
        assert ws is not None
        original_send = ws.send

        async def flaky_send(message: str | bytes, text: bool | None = None) -> None:
            if isinstance(message, str) and json.loads(message)["header"]["action"] == "continue-task":
                failed.set()
                raise RuntimeError("transient send boom")
            await original_send(message, text=text)

        monkeypatch.setattr(ws, "send", flaky_send)
        service.add_context(ContextTurn("u1", "a1"))
        await asyncio.wait_for(failed.wait(), timeout=5)
        await asyncio.sleep(0)
        assert service.is_usable
        monkeypatch.undo()

    with caplog.at_level(logging.WARNING, logger="eidolon.bailian"):
        await run_connected(stt, trigger_failure)

    assert "transient send boom" in caplog.text
    [task] = dashscope.tasks
    assert task.continue_tasks == []
    assert stt.is_usable


async def test_add_context_during_finish_task_sends_no_continue_task_after_finish(
    dashscope: FakeDashScope, monkeypatch: pytest.MonkeyPatch
):
    dashscope.keys[KEY] = "beijing"
    stt = BailianSTTService(api_key=KEY, model=DEFAULT_BAILIAN_STT_MODEL, region="beijing")
    connected = asyncio.Event()
    finish_started = asyncio.Event()
    release_finish = asyncio.Event()
    sent_actions: list[str] = []

    @stt.event_handler("on_connected")
    async def on_connected(_service: BailianSTTService) -> None:
        connected.set()

    async def hold_finish(_task) -> None:
        finish_started.set()
        await release_finish.wait()

    dashscope.on_finish_task = hold_finish

    worker = PipelineWorker(Pipeline([stt]), cancel_on_idle_timeout=False, enable_rtvi=False)
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    async def drive() -> None:
        await asyncio.wait_for(connected.wait(), timeout=5)
        ws = stt._websocket
        assert ws is not None
        original_send = ws.send

        async def record_send(message: str | bytes, text: bool | None = None) -> None:
            if isinstance(message, str):
                sent_actions.append(json.loads(message)["header"]["action"])
            await original_send(message, text=text)

        monkeypatch.setattr(ws, "send", record_send)
        await worker.queue_frame(EndFrame())
        await asyncio.wait_for(finish_started.wait(), timeout=5)
        stt.add_context(ContextTurn("u2", "a2"))
        await asyncio.sleep(0.05)
        release_finish.set()

    await asyncio.gather(runner.run(), drive())
    monkeypatch.undo()

    assert sent_actions == ["finish-task"]
    [task] = dashscope.tasks
    assert task.finished
    assert task.continue_tasks == []
    assert stt.is_usable

"""Google's Gemini Decision models on the Gemini Developer API's Decisions API as the judge
model: asked over /decisions with the state as text and the noul criteria named as Gemini
does, its answers read as System One's, how it is chosen and configured, and how its key
and model are tried as the server starts."""

import json
import logging

import httpx
import pytest

from eidolon.affinity_judge import ModelAffinityJudge
from eidolon.config import GeminiJudgeSettings, Settings
from eidolon.emotion import ModelEmotionJudge, SaidSegment, SegmentToJudge
from eidolon.judge import GeminiJudge, JudgeError, check_judge, judge_thresholds_for, open_judge
from eidolon.retrieval import ModelRetrievalJudge
from tests.test_retrieval_services import MANO, Handler, client

URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
SETTINGS = GeminiJudgeSettings("gemini-key", "gemini-decision-2")


def answered(answers: dict, tokens: int = 321) -> httpx.Response:
    return httpx.Response(200, json={
        "answers": answers,
        "usage": {
            "total_tokens": tokens,
            "total_input_tokens": tokens,
            "input_tokens_by_modality": [{"modality": "text", "tokens": tokens}],
            "total_output_tokens": 0,
        },
    })


def refused(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body)


def gemini(handle: Handler) -> GeminiJudge:
    return GeminiJudge("gemini-key", "gemini-decision-2", "https://gemini.test/v1beta", client(handle))


async def test_gemini_is_asked_through_decisions_with_noul_criteria_named_as_gemini_does():
    requests: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append({
            "url": str(request.url),
            "api_key": request.headers["x-goog-api-key"],
            "body": json.loads(request.content),
        })
        return answered({
            "needs_retrieval": {"type": "noul", "noul": 0.2, "confidence": 0.8},
            "recall": {"type": "noul", "noul": 0.1, "confidence": 0.9},
            "about_producer": {"type": "noul", "noul": 0.9, "confidence": 0.9},
        })

    judge = ModelRetrievalJudge(gemini(handle), judge_thresholds_for("typesafe/jev-1.13"))

    assert await judge.judge(MANO, [], "我家的猫今天生病了") == ("memories", None, False)

    [request] = requests
    assert request["url"] == "https://gemini.test/v1beta/decisions"
    assert request["api_key"] == "gemini-key"
    body = request["body"]
    assert body["model"] == "gemini-decision-2"
    assert body["input"] == (
        "角色：櫻木真乃\n上文：（对话刚开始）\n制作人最新的一句话：我家的猫今天生病了"
    )
    assert set(body["questions"]) == {"needs_retrieval", "recall", "about_producer"}
    criteria = body["questions"]["needs_retrieval"]["criteria"]
    assert set(criteria) == {"true_description", "false_description"}
    assert criteria["true_description"].startswith("需要回忆过去的具体经历")


async def test_gemini_answers_are_read_for_choice_and_score_questions():
    requests: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return answered({
            "affinity": {
                "type": "score", "score": 2.05,
                "probabilities": {"0": 0.0, "1": 0.0, "2": 0.9, "3": 0.1, "4": 0.0},
                "legend": {"0": "明显伤害了她", "1": "有点不舒服", "2": "没有影响",
                           "3": "有点开心", "4": "很开心"},
                "confidence": 0.9,
            },
            "out_of_line": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "manipulation": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "photo": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "emotion": {"type": "choice", "choice": "平静", "confidence": 0.7,
                        "probabilities": {"平静": 0.7, "开心": 0.3}},
            "nod": {"type": "choice", "choice": "都不是", "confidence": 0.8,
                    "probabilities": {"都不是": 0.8, "同意": 0.2}},
        })

    model = gemini(handle)
    judged, asked = await ModelAffinityJudge(
        model, judge_thresholds_for("typesafe/jev-1.13")
    ).judge(MANO, [], "我家的猫今天生病了", affinity=True, photo=True)
    assert judged is not None and (judged.level, judged.out_of_line, judged.manipulation) == (
        2, False, False,
    )
    assert asked is True
    # The score question's criteria stay an ordered list; the noul criteria are renamed.
    questions = requests[0]["questions"]
    assert isinstance(questions["affinity"]["criteria"], list)
    assert "true_description" in questions["out_of_line"]["criteria"]

    answer = await ModelEmotionJudge(model).judge_emotion(SegmentToJudge(
        MANO, "你今天很可爱", [], SaidSegment("ありがとうございます！", "谢谢！"),
    ))
    assert answer.emotions == {"calm": 0.7, "happy": 0.3}
    assert answer.nods == {None: 0.8, "yes": 0.2}
    assert requests[1]["input"] == (
        "角色：櫻木真乃\n制作人这句话：你今天很可爱\n这条回复前面几段：（这是回复的第一段）\n"
        "这一段台词：ありがとうございます！\n这一段的中文字幕：谢谢！"
    )


@pytest.mark.parametrize(
    "response, error",
    [
        (httpx.Response(500, text="upstream down"), "Gemini 返回 500"),
        (httpx.Response(200, text="not json"), "无法解析"),
        (httpx.Response(200, json={"usage": {}}), "无法解析"),
    ],
    ids=["http error", "not json", "no answers"],
)
async def test_gemini_failures_are_reported_as_judge_errors(response: httpx.Response, error: str):
    with pytest.raises(JudgeError, match=error):
        await gemini(lambda _: response).ask({"测试": "x"}, {"q": {"type": "noul"}})


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("JUDGE_PROVIDER", "GEMINI_JUDGE_API_KEY", "GEMINI_JUDGE_MODEL", "GEMINI_BASE_URL",
                 "JEV_API_KEY", "JEV_MODEL", "JEV_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHAT_LLM_BASE_URL", "http://llm.invalid/v1")
    monkeypatch.setenv("CHAT_LLM_API_KEY", "chat-key")
    monkeypatch.setenv("CHAT_LLM_MODEL", "chat-model")
    monkeypatch.setenv("JUDGE_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_JUDGE_API_KEY", "gemini-key")
    return monkeypatch


def test_gemini_is_chosen_with_its_own_key_and_defaults_to_decision_2(env: pytest.MonkeyPatch):
    env.setenv("JEV_API_KEY", "or-key")  # ignored
    assert Settings.from_env().judge == SETTINGS

    env.setenv("GEMINI_JUDGE_MODEL", "gemini-decision-1")
    env.setenv("GEMINI_BASE_URL", "https://gemini.test/v1beta/")
    assert Settings.from_env().judge == GeminiJudgeSettings(
        "gemini-key", "gemini-decision-1", "https://gemini.test/v1beta/"
    )


def test_gemini_without_its_key_stops_the_start(env: pytest.MonkeyPatch):
    env.delenv("GEMINI_JUDGE_API_KEY")

    with pytest.raises(RuntimeError, match="GEMINI_JUDGE_API_KEY"):
        Settings.from_env()


def test_open_judge_makes_a_gemini_judge():
    judge = open_judge(SETTINGS, client(lambda _: answered({})))

    assert isinstance(judge, GeminiJudge)


@pytest.mark.parametrize(
    "response, refusal",
    [
        # As the Gemini API answered on 2026-12-16.
        (refused(400, {"error": {
            "code": 400, "message": "API key not valid. Please pass a valid API key.",
            "status": "INVALID_ARGUMENT",
            "details": [{"reason": "API_KEY_INVALID"}],
        }}), "GEMINI_JUDGE_API_KEY 无效"),
        (refused(404, {"error": {
            "message": "Requested model not found. See https://ai.google.dev/gemini-api/docs/models "
                       "for a list of available models.",
            "code": "not_found",
        }}), "GEMINI_JUDGE_MODEL 不对"),
        (refused(400, {"error": {"message": "Model name cannot be empty.", "code": "invalid_request"}}),
         "GEMINI_JUDGE_MODEL 不对"),
    ],
    ids=["bad key", "bad model", "missing model"],
)
async def test_what_gemini_refuses_stops_the_start(response: httpx.Response, refusal: str):
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return response

    with pytest.raises(RuntimeError, match=refusal):
        await check_judge(SETTINGS, client(handle))

    [request] = asked
    assert str(request.url) == URL and len(json.loads(request.content)["questions"]) == 1


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out", request=request)


@pytest.mark.parametrize(
    "handle",
    [
        lambda _: httpx.Response(429, json={"error": {"message": "Resource exhausted", "code": 429}}),
        unreachable,
    ],
    ids=["throttled", "unreachable"],
)
async def test_gemini_busy_or_out_of_reach_only_warns_as_the_server_starts(
    caplog: pytest.LogCaptureFixture, handle: Handler
):
    with caplog.at_level(logging.WARNING):
        await check_judge(SETTINGS, client(handle))

    assert "starting anyway" in caplog.text


async def test_gemini_answering_starts_without_a_word(caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.WARNING):
        await check_judge(SETTINGS, client(lambda _: answered({"check": {"type": "noul", "noul": 0.3}})))

    assert caplog.text == ""

"""The `eidolon` command: runs the server, and lets the admin manage users.

    eidolon                          run the server (same as `eidolon serve`)
    eidolon user list                every user: id, name, sign-in methods (each with the
                                     `provider:subject` EIDOLON_ADMINS lists), when made,
                                     whether banned (users are made by signing in)
    eidolon user ban <id> [--note …] ban a user, with a note only admins see, signing them
                                     out everywhere; the server hangs up their calls within
                                     seconds (the same as banning in the admin console)
    eidolon user unban <id>
    eidolon user usage <id>          the user's text turns and calls in the last 24 hours,
                                     by hour, and how many were on their own keys; the last
                                     7 and 30 days are in the admin console's user details
    eidolon story import-csv <dir>   import SCTranslationData story CSVs into the story corpus
                                     and report each character's story catalog
    eidolon story import-json <dir>  the same for the game's own script JSON, filling in what
                                     SCTranslationData lacks
    eidolon story sync               import SCTranslationData, then the card, produce and event
                                     episodes it lacks from the ShinyColorsDB mirror; exits 2
                                     if the mirror failed
    eidolon world sync               import the idols, units, president and clerk from
                                     im@sparql and the official unit pages, and the releases
                                     and songs from Lantis (singers it leaves out from
                                     ふじわらはじめ), and the lives from the official
                                     sites with each day's performers from wikiwiki,
                                     into the world setting beside the
                                     character configuration, and report what changed; the
                                     old file stays if a source failed
    eidolon character draft-sheet <id>
                                     have the background model draft a character's sheet
                                     from the episodes she is cast in, for review
    eidolon stand fetch              fetch the stands of each character with an idol that
                                     the build directory lacks from ShinyColorsDB; exits 2
                                     if it could not be reached, keeping what was fetched
    eidolon stand outfits            list the outfits of each character with an idol from
                                     the stands fetched, into the build directory
    eidolon stand upload             upload the outfits the lists name, their thumbnails and
                                     the lists to the S3-compatible bucket, skipping what it
                                     has as it is; exits 2 if the bucket failed
    eidolon bar upload <audio dir>   upload the original game's tracks and sound effects
                                     the bar's audio list names, from the deployer's
                                     extracted audio directory, to the stands' bucket, and
                                     last the manifest of what it has; exits 2 if the
                                     bucket failed, 3 if some files were missing
    eidolon letter-music upload <dir>
                                     upload the music under letters the list beside the
                                     character configuration names, from the deployer's
                                     directory, to the stands' bucket; exits 2 if the
                                     bucket failed, 3 if some files were missing
    eidolon reading draft            draft the readings file beside the character
                                     configuration from the characters' sheets and the
                                     world setting, or fill in the phonemes it lacks and
                                     add who it lacks, leaving the rest as it is (needs
                                     the development dependencies)
    eidolon greeting upload          voice the greetings and call openers the character
                                     configuration has in each one's voice on the
                                     deployer's Fish Audio key, and put those the stands'
                                     bucket lacks in it, deleting the old ones and those no
                                     character has any more; exits 2
                                     if the bucket could not be listed, 3 if some could not
                                     be voiced, put or deleted
    eidolon backup [--source cron]   back the database up, compressed and encrypted to the
                                     deployer's age key, to the private bucket, and delete
                                     the backups past the retention save the newest,
                                     recording the run; exits 2 if the copy failed, 3 if
                                     the upload did, 4 if deleting the old ones did, 6 if
                                     another backup was under way
    eidolon restore [--check] <file> put the database in a backup the deployer decrypted,
                                     .db or .db.gz, in place of this one, with the server
                                     stopped (deploy/db-restore.sh), if it is whole and has
                                     this project's tables, leaving it alone if not; and
                                     say how many users it has; --check only checks it
    eidolon doctor [--json]          try each service .env configures, the way the server
                                     reaches it, through the proxy and direct, and say
                                     what is wrong and what to change; exits 1 if anything
                                     is (docs/agents/deploying.md)
    eidolon reembed                  after changing the embedding service, model or
                                     dimensions, embed the story corpus, character facts,
                                     work facts, and memories again from
                                     the text in the database and the world setting
    eidolon eval rerank [--model M]  score the reranker on the calibration set, to set its
                                     thresholds
    eidolon eval retrieval [--mode vector|fts|hybrid] [--k N] [--file F] [--db P] [--characters P] [--save F] [--compare F]
                                     score candidate retrieval (recall@k and MRR) on the
                                     calibration set without calling the reranker, and save
                                     or compare baselines
    eidolon eval judge [--provider P] [--model M] [--only K] [--json F]
                                     ask the judge model the judge eval set's turns and
                                     segments, or only those of kind K, to set its
                                     thresholds and compare models
    eidolon eval memory [--json F]
                                     take the memory eval set's turns on the deployer's
                                     background model, embedder, reranker and judge
                                     model, and count what passes by category
    eidolon eval moments --html F [--model M] [--runs N]
                                     have the deployer's chat model, or model M, write the
                                     moments eval set's moments and replies, N times each,
                                     into the page F, the parts made do without marked
"""

import argparse
import asyncio
import io
import logging
import os
import sys
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from eidolon.clock import utc_now
from eidolon.config import (
    JUDGE_PROVIDERS,
    Settings,
    UsageLimits,
    characters_path_from_env,
    database_path_from_env,
    event_names_path_from_env,
    mirror_cache_path_from_env,
    story_path_from_env,
)
from eidolon.data_access import Database
from eidolon.identity import PROVIDER_LABELS
from eidolon.store import NotFound, Store
from eidolon.usage import Tally, UsageLimiter

if TYPE_CHECKING:
    from eidolon.game_catalog import GameCatalog


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # a Windows console's code page (GBK) has no ✓ nor ✗: shown as ?, not failed on
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        return _serve()
    if args.command == "doctor":
        from eidolon.doctor import run

        return asyncio.run(run(args.json))
    if args.command == "story" and args.action == "sync":
        return asyncio.run(_sync_story(args))
    if args.command == "story":
        return asyncio.run(_import_story(args))
    if args.command == "world":
        return asyncio.run(_sync_world(args))
    if args.command == "character":
        return asyncio.run(_draft_sheet(args))
    if args.command == "stand" and args.action == "fetch":
        return asyncio.run(_stand_fetch(args))
    if args.command == "stand" and args.action == "outfits":
        return _stand_outfits(args)
    if args.command == "stand":
        return asyncio.run(_stand_upload(args))
    if args.command == "bar":
        return asyncio.run(_bar_upload(args))
    if args.command == "letter-music":
        return asyncio.run(_letter_music_upload(args))
    if args.command == "reading":
        return _draft_readings(args)
    if args.command == "greeting":
        return asyncio.run(_greeting_upload(args))
    if args.command == "backup":
        return asyncio.run(_backup(args))
    if args.command == "restore":
        return _restore(args)
    if args.command == "reembed":
        return asyncio.run(_reembed(args))
    if args.command == "eval" and args.action == "retrieval":
        return asyncio.run(_eval_retrieval(args))
    if args.command == "eval" and args.action == "judge":
        return asyncio.run(_eval_judge(args))
    if args.command == "eval" and args.action == "memory":
        return asyncio.run(_eval_memory(args))
    if args.command == "eval" and args.action == "moments":
        return asyncio.run(_eval_moments(args))
    if args.command == "eval":
        return asyncio.run(_eval_rerank(args))

    return asyncio.run(_user_command(args))


async def _user_command(args: argparse.Namespace) -> int:
    from eidolon.data_access import Database

    db = Database(args.db or database_path_from_env())
    try:
        await args.run(db, args)
    except NotFound as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        await db.close()
    return 0


GRACEFUL_SHUTDOWN_SECONDS = 20
"""How long, in seconds, requests under way are given to finish as the server stops; within
the grace compose gives it (`stop_grace_period` in docker-compose.prod.yml)."""


def _serve() -> int:
    import uvicorn
    from loguru import logger

    from eidolon import server_logs
    from eidolon.app import create_app
    from eidolon.assembly import build

    # Pipecat logs through loguru, which shows everything down to DEBUG unless told
    # otherwise: what users said, and what calls send to services on their own keys.
    logger.remove()
    logger.add(sys.stderr, level="INFO")

    server_logs.configure()

    try:  # missing settings, an unusable DashScope key or Cloudflare token, a broken
        # character configuration
        settings = Settings.from_env()
        settings = asyncio.run(_find_dashscope_region(settings))
        asyncio.run(_check_judge(settings))
        backend = build(settings)
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    try:  # an unfit chat model
        asyncio.run(_check_chat_llm(settings))
    except RuntimeError as e:
        asyncio.run(backend.aclose())
        print(e, file=sys.stderr)
        return 1
    app = create_app(backend)
    uvicorn.run(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        log_config=server_logs.uvicorn_log_config(),
        # Calls are no requests: they are hung up after, as the backend closes.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    return 0


async def _find_dashscope_region(settings: Settings) -> Settings:
    """The settings with the region the deployer's DashScope key works in, found by trying
    it, if Alibaba Cloud Model Studio is to hear calls on it; raises RuntimeError saying
    why, if it cannot."""
    from eidolon.bailian import BailianCheckFailed, find_region

    key = settings.stt_key
    if key is None or key.provider != "bailian":
        return settings
    try:
        region = await find_region(
            key.api_key, settings.bailian_stt_model, settings.proxy.proxy_for("stt")
        )
    except BailianCheckFailed as e:
        raise RuntimeError(f"阿里云百炼的 DASHSCOPE_API_KEY 用不了：{e}") from None
    return replace(settings, dashscope_region=region)


async def _check_judge(settings: Settings) -> None:
    """Tries Cloudflare's, Model Studio's or Gemini's credentials, through the proxy or direct,
    as `.env` has it."""
    from eidolon.judge import JUDGE_TIMEOUT, check_judge
    from eidolon.proxy import open_client

    async with open_client(settings.proxy.proxy_for("judge"), JUDGE_TIMEOUT) as client:
        await check_judge(settings.judge, client)


async def _check_chat_llm(settings: Settings) -> None:
    """Checks the chat model on a client of its own, through the proxy or direct, as
    `.env` has it: the server's run in uvicorn's event loop, and an HTTP client cannot
    move between loops."""
    from eidolon.llm.providers import LLM_TIMEOUT, check_chat_models, open_chat_models
    from eidolon.proxy import open_client

    proxy = settings.proxy.proxy_for("chat_llm")
    models = open_chat_models(settings.chat_model, open_client(proxy, LLM_TIMEOUT))
    try:
        await check_chat_models(models, settings.chat_model)
    finally:
        await models.aclose()


async def _import_story(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import EmbeddingSettings
    from eidolon.corpus import StoryCorpus
    from eidolon.data_access import Database
    from eidolon.embedding import EmbeddingError, open_embedder
    from eidolon.story_import import import_csv_directory, import_json_directory

    if not args.directory.is_dir():
        print(f"找不到剧情目录 {args.directory}", file=sys.stderr)
        return 1
    try:
        characters = load_characters(args.characters or characters_path_from_env())
        settings = EmbeddingSettings.required_from_env()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    embedder = open_embedder(settings)
    try:
        db = Database(args.db or database_path_from_env())
        try:
            corpus = StoryCorpus(db, embedder)
            import_stories = (
                import_json_directory if args.action == "import-json" else import_csv_directory
            )
            report = await import_stories(args.directory, corpus, characters.values())
            catalogs = {c.name: await corpus.catalog(c.id) for c in characters.values()}
        finally:
            await db.close()
    except EmbeddingError as e:
        print(f"导入中断（已导入的剧情会保留，重新运行即可继续）：{e}", file=sys.stderr)
        return 1
    finally:
        await embedder.aclose()
    for warning in report.warnings:
        print(f"注意：{warning}", file=sys.stderr)
    for entry in report.looks_like_failures:
        print(
            f"注意：{entry.episode_id}「{entry.title}」标题像失败结局，但不在失败结局的规则里，已照常导入",
            file=sys.stderr,
        )
    print(
        f"已导入 {report.imported} 段剧情，跳过 {report.skipped_failures} 段失败结局"
        f"（其中 {report.removed} 段从剧情库移除），新向量化 {report.embedded_passages} 段文本"
    )
    if report.csv_versions_kept:
        print(f"另有 {report.csv_versions_kept} 段剧情已从 CSV 导入（带中文翻译），保留 CSV 版本")
    for name, catalog in catalogs.items():
        episodes = sum(len(source.episodes) for source in catalog)
        print(f"剧情目录 {name}：{len(catalog)} 张卡或活动，{episodes} 段剧情")
    return 0


async def _sync_story(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import EmbeddingSettings
    from eidolon.corpus import StoryCorpus
    from eidolon.data_access import Database
    from eidolon.embedding import EmbeddingError, open_embedder
    from eidolon.mirror import Mirror
    from eidolon.story_sync import load_event_names, sync_stories

    story = args.story or story_path_from_env()
    if not story.is_dir():
        print(f"找不到 SCTranslationData 的剧情目录 {story}", file=sys.stderr)
        return 1
    try:
        characters = load_characters(args.characters or characters_path_from_env())
        event_names = load_event_names(
            args.events or event_names_path_from_env(), required=args.events is not None
        )
        settings = EmbeddingSettings.required_from_env()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    game, fresh = _game_catalog(args.game_catalog)

    progress = logging.StreamHandler()  # the first sync takes an hour or two
    progress.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    for name in ("eidolon.story_sync", "eidolon.story_import", "eidolon.mirror"):
        logging.getLogger(name).addHandler(progress)
        logging.getLogger(name).setLevel(logging.INFO)
    embedder = open_embedder(settings)
    mirror = Mirror()
    try:
        db = Database(args.db or database_path_from_env())
        try:
            report = await sync_stories(
                story,
                args.cache or mirror_cache_path_from_env(),
                StoryCorpus(db, embedder),
                characters.values(),
                mirror,
                catalog=fresh,
                event_names=event_names,
                # Names do not go stale.
                game_event_names=game.event_names() if game is not None else None,
                idols=args.idol,
            )
        finally:
            await db.close()
    except EmbeddingError as e:
        print(f"同步中断（已导入的剧情和已下载的剧本会保留，重新运行即可继续）：{e}", file=sys.stderr)
        return 1
    finally:
        await mirror.aclose()
        await embedder.aclose()
    for warning in [*report.translated.warnings, *report.untranslated.warnings]:
        print(f"注意：{warning}", file=sys.stderr)
    _print_card_source(fresh, report.api_error)
    translated, untranslated = report.translated, report.untranslated
    print(
        f"汉化版：新增 {translated.added} 段，更新 {translated.imported - translated.added} 段"
        f"（其中 {translated.untranslated_replaced} 段取代了原文剧情），"
        f"跳过 {translated.skipped_failures} 段失败结局（其中 {translated.removed} 段从剧情库移除）"
    )
    print(
        f"原文剧情：下载 {report.downloaded} 个剧本，新增 {untranslated.added} 段，"
        f"更新 {untranslated.imported - untranslated.added} 段；"
        f"本次检查的卡牌和相册中有 {report.translations_kept} 段已有汉化版，保留汉化版"
    )
    if report.missing:
        print(f"卡牌列出的剧本中有 {report.missing} 个镜像和官方 CDN 上都还没有，下次同步再试")
    if report.album_missing:
        print(f"相册列出的剧本中有 {report.album_missing} 个镜像和官方 CDN 上都没有，相册有变化时再试")
    if report.unnamed_events:
        events = "、".join(f"{event:03d}" for event in report.unnamed_events)
        print(f"活动名对照表里还没有这些活动，暂用「活动剧情 NNN」：{events}")
    if suspects := report.looks_like_failures:
        print(f"以下 {len(suspects)} 段培育剧情标题像失败结局，但不在失败结局的规则里，已照常导入，请人工核对：")
        for entry in suspects:
            print(f"  {entry.episode_id}「{entry.title}」")
    print(
        f"共跳过 {report.skipped_failures} 段失败结局，新向量化 {report.embedded_passages} 段文本"
    )
    if report.mirror_error is not None:
        print(
            f"无法从镜像拉取原文剧情（汉化版已照常导入，下次同步会接着拉取）：{report.mirror_error}",
            file=sys.stderr,
        )
        return 2
    return 0


async def _sync_world(args: argparse.Namespace) -> int:
    from datetime import date

    from eidolon import world_sync
    from eidolon.world import world_path

    path = world_path(args.characters or characters_path_from_env())
    client = world_sync.open_client()
    try:
        report = await world_sync.sync_world(path, client, date.today())
    except world_sync.WorldSyncError as e:
        print(f"导入失败，资料文件没有改动：{e}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    for line in report.lines():
        print(line)
    return 0


async def _stand_fetch(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import stand_build_path_from_env
    from eidolon.mirror import Mirror
    from eidolon.stand_fetch import fetch_stands

    progress = logging.StreamHandler()  # the first fetch takes a quarter of an hour or so
    progress.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    for name in ("eidolon.stand_fetch", "eidolon.mirror"):
        logging.getLogger(name).addHandler(progress)
        logging.getLogger(name).setLevel(logging.INFO)
    mirror = Mirror()
    _, fresh = _game_catalog(args.game_catalog)
    try:
        characters = load_characters(
            args.characters or characters_path_from_env(), require_sheets=False
        )
        report = await fetch_stands(
            args.build or stand_build_path_from_env(), characters.values(), mirror, fresh
        )
    except (RuntimeError, OSError) as e:  # SourceLayoutError, a broken character configuration
        print(e, file=sys.stderr)
        return 1
    finally:
        await mirror.aclose()
    for skipped in report.skipped:
        print(f"注意：{skipped}", file=sys.stderr)
    _print_card_source(fresh, report.api_error)
    print(f"拉取了 {len(report.fetched)} 套新衣装（{report.fetched_bytes / 1_000_000:.1f} MB）")
    if report.error:
        source = "镜像和官方 CDN" if fresh is not None else "ShinyColorsDB"
        print(
            f"没能从 {source} 拉取完新卡（已拉取的都保留，下次同步再拉剩下的）：{report.error}",
            file=sys.stderr,
        )
        return 2
    return 0


def _game_catalog(path: Path | None) -> tuple["GameCatalog | None", "GameCatalog | None"]:
    """What `npm run game:catalog` saved at `path` (by default `EIDOLON_GAME_CATALOG_PATH`),
    if anything, and the same if it is fresh enough to take the cards from. One that
    cannot be read, or has not been saved again for a while (a lapsed login), is said so
    on stderr: the sync takes the cards from ShinyColorsDB alone."""
    from eidolon.config import game_catalog_path_from_env
    from eidolon.game_catalog import FRESH_FOR, GameCatalog, GameCatalogError

    try:
        game = GameCatalog.load(path or game_catalog_path_from_env())
    except GameCatalogError as e:
        print(f"注意：游戏目录读不了，这次只问 ShinyColorsDB：{e}", file=sys.stderr)
        return None, None
    if game is not None and not game.is_fresh():
        print(
            f"注意：游戏目录已经 {game.age().days} 天没更新（超过 {FRESH_FOR.days} 天），这次只问 ShinyColorsDB；"
            "多半是登录态失效了，看 npm run game:catalog 的输出，需要时重新 npm run game:login",
            file=sys.stderr,
        )
        return game, None
    return game, game


def _print_card_source(fresh: "GameCatalog | None", api_error: str | None) -> None:
    if fresh is None:
        return
    hours = fresh.age().total_seconds() / 3600
    print(f"卡牌和衣装先取自游戏目录（{hours:.0f} 小时前保存），ShinyColorsDB 补上它没有的")
    if pending := fresh.cards_pending:
        print(f"游戏目录里还有 {pending} 张卡没查过剧情，之后每次 game:catalog 接着查")
    if api_error is not None:
        print(f"注意：这次没能问 ShinyColorsDB（不影响游戏目录里有的卡）：{api_error}", file=sys.stderr)


def _stand_outfits(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import stand_build_path_from_env
    from eidolon.stand_outfits import list_path, make_outfit_lists

    try:
        characters = load_characters(
            args.characters or characters_path_from_env(), require_sheets=False
        )
        build = args.build or stand_build_path_from_env()
        report = make_outfit_lists(build, characters.values())
    except (RuntimeError, OSError) as e:  # SourceLayoutError, a broken character configuration
        print(e, file=sys.stderr)
        return 1
    for warning in report.warnings:
        print(f"注意：{warning}", file=sys.stderr)
    if not report.lists:
        print("角色配置里没有配 idol_id 的角色，没有生成衣装清单")
    for outfits in report.lists:
        print(
            f"{outfits.character}：{len(outfits.cards)} 张卡，{len(outfits.outfits)} 套衣装"
            f"（{build / list_path(outfits.idol_id)}）"
        )
    return 0


async def _stand_upload(args: argparse.Namespace) -> int:
    import time

    from eidolon.config import stand_build_path_from_env
    from eidolon.s3 import Bucket, S3Error, S3Settings
    from eidolon.stand_upload import upload_stands

    try:
        settings = S3Settings.from_env()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    started = time.monotonic()
    bucket = Bucket(settings)
    try:
        report = await upload_stands(args.build or stand_build_path_from_env(), bucket)
    except S3Error as e:
        print(f"上传中断（已上传的不会重复上传，重新运行即可继续）：{e}", file=sys.stderr)
        return 2
    except (RuntimeError, OSError) as e:  # no outfit lists, or the source lacks a file they name
        print(e, file=sys.stderr)
        return 1
    finally:
        await bucket.aclose()
    if report.missing_thumbnails:
        print(
            f"注意：{len(report.missing_thumbnails)} 套衣装还没有缩略图，没有上传：{'、'.join(report.missing_thumbnails)}",
            file=sys.stderr,
        )
    print(
        f"上传 {report.uploaded} 个文件（{report.uploaded_bytes / 1_000_000:.1f} MB），"
        f"{report.unchanged} 个存储桶里已有、内容没变，没有上传；用时 {time.monotonic() - started:.0f} 秒"
    )
    return 0


async def _bar_upload(args: argparse.Namespace) -> int:
    from eidolon.bar_upload import bar_audio_path, load_bar_audio, upload_bar_audio
    from eidolon.s3 import Bucket, S3Error, S3Settings

    try:
        catalog = load_bar_audio(bar_audio_path(args.characters or characters_path_from_env()))
        settings = S3Settings.from_env(purpose="上传酒吧的音频")
    except RuntimeError as e:  # a broken list, settings missing
        print(e, file=sys.stderr)
        return 1
    if not args.audio.is_dir():
        print(f"找不到原版提取目录里的音频目录 {args.audio}", file=sys.stderr)
        return 1
    bucket = Bucket(settings)
    try:
        report = await upload_bar_audio(args.audio, catalog, bucket)
    except S3Error as e:
        print(f"上传中断，没有写 manifest（已上传的不会重复上传，重新运行即可继续）：{e}", file=sys.stderr)
        return 2
    finally:
        await bucket.aclose()
    print(
        f"上传 {report.uploaded} 个文件（{report.uploaded_bytes / 1_000_000:.1f} MB），"
        f"{report.unchanged} 个存储桶里已有、内容没变，没有上传；写好了 bar/manifest.json"
    )
    if report.missing:
        print(
            f"{len(report.missing)} 个文件在 {args.audio} 里找不到，没有上传：{'、'.join(report.missing)}",
            file=sys.stderr,
        )
        return 3
    return 0


async def _letter_music_upload(args: argparse.Namespace) -> int:
    from eidolon.letter_music import (
        PREFIX,
        LetterMusicError,
        letter_music_path,
        load_letter_music,
        upload_letter_music,
    )
    from eidolon.s3 import Bucket, S3Error, S3Settings

    path = letter_music_path(args.characters or characters_path_from_env())
    try:
        music = load_letter_music(path)
        if not music:
            raise LetterMusicError(f"找不到信的配乐清单 {path}")
        settings = S3Settings.from_env(purpose="上传信的配乐")
    except RuntimeError as e:  # a broken list or none, settings missing
        print(e, file=sys.stderr)
        return 1
    if not args.music.is_dir():
        print(f"找不到配乐所在的目录 {args.music}", file=sys.stderr)
        return 1
    bucket = Bucket(settings)
    try:
        report = await upload_letter_music(args.music, music, bucket)
    except S3Error as e:
        print(f"上传中断（已上传的不会重复上传，重新运行即可继续）：{e}", file=sys.stderr)
        return 2
    finally:
        await bucket.aclose()
    print(
        f"上传 {len(report.uploaded)} 首到 {PREFIX}（{report.uploaded_bytes / 1_000_000:.1f} MB），"
        f"{report.unchanged} 首存储桶里已有、内容没变，没有上传"
    )
    if report.missing:
        print(
            f"{len(report.missing)} 个文件在 {args.music} 里找不到，没有上传：{'、'.join(report.missing)}",
            file=sys.stderr,
        )
        return 3
    return 0


def _draft_readings(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.readings import load_readings, readings_path
    from eidolon.world import load_world, world_path

    try:
        from eidolon.reading_draft import draft_readings, write_readings

        import pyopenjtalk  # noqa: F401
    except ImportError:
        print(
            "生成读音要用开发依赖里的 pyopenjtalk-plus：在 backend 下运行 uv sync，"
            "再用 uv run eidolon reading draft",
            file=sys.stderr,
        )
        return 1
    characters_path = args.characters or characters_path_from_env()
    path = readings_path(characters_path)
    try:
        characters = load_characters(characters_path, require_sheets=False)
        world = load_world(world_path(characters_path))
        existing = load_readings(path)
    except RuntimeError as e:  # a broken character configuration, world setting or file
        print(e, file=sys.stderr)
        return 1
    readings, report = draft_readings(existing, characters.values(), world)
    write_readings(path, readings)
    print(f"写入了 {path}，共 {len(readings)} 条")
    if report.added:
        print(f"新增 {len(report.added)} 条：{'、'.join(report.added)}")
    if report.filled:
        print(f"补上音素 {len(report.filled)} 条：{'、'.join(report.filled)}")
    if report.unread:
        print(
            f"这几位的人设开头没有「名字（せい めい）」，没有生成，请手写："
            f"{'、'.join(report.unread)}"
        )
    if world is None:
        print("没有世界设定（eidolon world sync），组合名和工作人员没有生成")
    return 0


async def _greeting_upload(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.greetings import FishAudioSettings, upload_greetings
    from eidolon.readings import load_readings, readings_path
    from eidolon.s3 import S3Error, S3Settings

    characters_path = args.characters or characters_path_from_env()
    try:
        characters = load_characters(characters_path, require_sheets=False)
        readings = load_readings(readings_path(characters_path))
        bucket = S3Settings.from_env(purpose="上传招呼和开场白")
        fish = FishAudioSettings.from_env()
    except RuntimeError as e:  # a broken character configuration or readings, settings missing
        print(e, file=sys.stderr)
        return 1
    try:
        report = await upload_greetings(characters.values(), bucket, fish, readings)
    except S3Error as e:
        print(f"列不出存储桶里已有的招呼和开场白，什么都没有合成：{e}", file=sys.stderr)
        return 2
    for key in report.deleted:
        print(f"删除了旧版本 {key}")
    voiced = f"：{'、'.join(report.voiced)}" if report.voiced else ""
    print(
        f"合成并上传了 {len(report.voiced)} 句招呼和开场白{voiced}；"
        f"{report.unchanged} 句存储桶里已有，没有重新合成"
    )
    for name, why in report.failed:
        print(f"{name}：{why}", file=sys.stderr)
    if report.failed:
        print(
            f"{len(report.failed)} 处没有处理完，见上方；改好后重新运行即可，已上传的不会重复合成",
            file=sys.stderr,
        )
    return report.exit_code


async def _backup(args: argparse.Namespace) -> int:
    import sqlite3
    import time

    from eidolon.backup import EXPORT_FAILED, Backups, describe
    from eidolon.data_access import Database

    started = time.monotonic()
    try:
        db = Database(args.db or database_path_from_env())
        try:
            report = await Backups(db, utc_now).run(args.source)
        finally:
            await db.close()
    except sqlite3.Error as e:  # not a missing setting, which exiting 1 would say
        print(f"没有备份：备份记录写不进数据库：{e}", file=sys.stderr)
        return EXPORT_FAILED
    for wrong, line in describe(report):
        print(line, file=sys.stderr if wrong else sys.stdout)
    if report.config_error is not None or report.busy:
        return report.exit_code
    print(f"用时 {time.monotonic() - started:.0f} 秒")
    return report.exit_code


def _restore(args: argparse.Namespace) -> int:
    from eidolon.restore import NotRestored, check, restore

    database = args.db or database_path_from_env()
    try:
        if args.check:
            users = check(args.file, database)
            print(f"{args.file} 通过了检查，库里有 {users} 位用户")
            return 0
        restored = restore(args.file, database, utc_now)
    except (NotRestored, OSError) as e:  # OSError: the rename
        print(f"没有恢复，现在的数据库没有换：{e}", file=sys.stderr)
        return 1
    print(f"已用 {args.file} 替换 {database}，恢复进来的库里有 {restored.users} 位用户")
    if restored.abandoned:
        print(f"备份时正在进行的 {restored.abandoned} 条备份记录已标成没有完成")
    return 0


async def _draft_sheet(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import LLMSettings
    from eidolon.corpus import StoryCorpus
    from eidolon.data_access import Database
    from eidolon.embedding import NoEmbedder
    from eidolon.llm import LLMError
    from eidolon.llm.providers import open_llm
    from eidolon.sheet_draft import (
        DEFAULT_BUDGET,
        CannotWrite,
        NoEpisodes,
        SheetReviewed,
        check_output,
        draft_sheet,
    )

    try:
        characters = load_characters(
            args.characters or characters_path_from_env(), require_sheets=False
        )
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    character = characters.get(args.character_id)
    if character is None:
        print(f"角色配置里没有 {args.character_id}（有 {'、'.join(characters)}）", file=sys.stderr)
        return 1
    target = args.output or character.sheet_path
    assert target is not None, "characters come from a configuration file"
    budget = args.budget or DEFAULT_BUDGET
    if budget < 1000:
        print("--budget 至少为 1000", file=sys.stderr)
        return 1
    try:  # before anything is spent on it
        path = check_output(target, args.force)
    except SheetReviewed as e:
        print(f"{e}，不会覆盖；确实要重新生成请加 --force", file=sys.stderr)
        return 1
    except CannotWrite as e:
        print(e, file=sys.stderr)
        return 1
    try:
        llm_settings = LLMSettings.background_from_env()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1

    progress = logging.StreamHandler()  # drafting takes minutes; say how far it has got
    progress.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    logging.getLogger("eidolon.sheet_draft").addHandler(progress)
    logging.getLogger("eidolon.sheet_draft").setLevel(logging.INFO)
    llm = open_llm(llm_settings)
    db = Database(args.db or database_path_from_env())
    try:
        report = await draft_sheet(
            character, StoryCorpus(db, NoEmbedder()), llm, output=path, overwrite=args.force,
            budget=budget,
        )
    except (NoEpisodes, LLMError) as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        await db.close()
        await llm.aclose()
    sampled = (
        f"（素材太多，均匀抽取了其中 {report.episodes_read} 段）"
        if report.episodes_read < report.episodes_cast
        else ""
    )
    print(
        f"已根据 {character.name} 出场的 {report.episodes_cast} 段剧情{sampled}生成人设初稿，"
        f"共请求后台模型 {report.requests} 次：{path}"
    )
    print("请人工校对，校对完成后删除文件第一行的草稿标记。")
    return 0


async def _reembed(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import EmbeddingSettings
    from eidolon.embedding import EmbeddingError, open_embedder
    from eidolon.reembed import reembed
    from eidolon.world import load_world, world_path

    try:
        characters_path = args.characters or characters_path_from_env()
        characters = load_characters(characters_path)
        world = load_world(world_path(characters_path))
        settings = EmbeddingSettings.required_from_env()
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1

    progress = logging.StreamHandler()  # a whole corpus takes a while
    progress.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    logging.getLogger("eidolon.reembed").addHandler(progress)
    logging.getLogger("eidolon.reembed").setLevel(logging.INFO)
    embedder = open_embedder(settings)
    try:
        report = await reembed(
            args.db or database_path_from_env(), characters.values(), embedder, world=world
        )
    except EmbeddingError as e:
        print(
            f"重新向量化中断（已完成的部分会保留，旧向量没有删除，重新运行即可继续）：{e}",
            file=sys.stderr,
        )
        return 1
    finally:
        await embedder.aclose()
    print(f"向量化模型：{embedder.model}")
    for each in report.embedded:
        print(f"{each.label}：新向量化 {each.count} {each.unit}")
    print(f"删除了其他模型的 {report.forgotten} 个向量")
    return 0


async def _eval_rerank(args: argparse.Namespace) -> int:
    from dataclasses import replace

    from eidolon.characters import load_characters
    from eidolon.config import EmbeddingSettings, RerankSettings
    from eidolon.data_access import Database
    from eidolon.embedding import EmbeddingError, open_embedder
    from eidolon.rerank import RerankError, SiliconFlowReranker, thresholds_for
    from eidolon.rerank_eval import CalibrationError, evaluate, load_calibration, report
    from eidolon.retrieval import open_reference_sources
    from eidolon.world import load_world, world_path

    try:
        characters_path = args.characters or characters_path_from_env()
        characters = load_characters(characters_path)
        world = load_world(world_path(characters_path))
        calibration = load_calibration(args.file, world)
        embedding = EmbeddingSettings.required_from_env()
        rerank = RerankSettings.from_env()
        if rerank is None:
            raise RuntimeError("环境变量 SILICONFLOW_API_KEY 未设置（重排需要）")
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 1
    if args.model:
        rerank = replace(rerank, model=args.model)
    warnings = logging.StreamHandler()  # missing vectors skew the calibration
    warnings.setFormatter(logging.Formatter("注意：%(message)s"))
    logging.getLogger("eidolon.retrieval").addHandler(warnings)
    embedder = open_embedder(embedding)
    reranker = SiliconFlowReranker(rerank.api_key, rerank.model, rerank.base_url)
    db = Database(args.db or database_path_from_env())
    try:
        sources = open_reference_sources(db, embedder, characters.values(), world)
        results = await evaluate(calibration, characters, reranker, sources)
    except (CalibrationError, EmbeddingError, RerankError) as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        await db.close()
        await embedder.aclose()
        await reranker.aclose()
    print(report(results, rerank.model, thresholds_for(rerank)))
    return 0


async def _eval_retrieval(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import EmbeddingSettings
    from eidolon.data_access import Database
    from eidolon.embedding import ClosableEmbedder, EmbeddingError, NoEmbedder, open_embedder
    from eidolon.rerank_eval import CalibrationError, load_calibration
    from eidolon.retrieval import CANDIDATES_PER_SOURCE, open_reference_sources
    from eidolon.retrieval_eval import (
        RetrievalEvalError,
        evaluate_retrieval,
        load_baseline,
        report_retrieval,
        save_baseline,
        summarize_retrieval,
        validate_retrieval_options,
    )
    from eidolon.world import load_world, world_path

    k = CANDIDATES_PER_SOURCE if args.k is None else args.k
    try:
        validate_retrieval_options(args.mode, k)
        baseline = load_baseline(args.compare) if args.compare else None
        characters_path = args.characters or characters_path_from_env()
        characters = load_characters(characters_path)
        world = load_world(world_path(characters_path))
        calibration = load_calibration(args.file, world)
        embedding = EmbeddingSettings.required_from_env() if args.mode != "fts" else None
    except (RuntimeError, CalibrationError, RetrievalEvalError) as e:
        print(e, file=sys.stderr)
        return 1
    warnings = logging.StreamHandler()  # missing vectors skew vector/hybrid retrieval eval
    warnings.setFormatter(logging.Formatter("注意：%(message)s"))
    logging.getLogger("eidolon.retrieval").addHandler(warnings)
    embedder: ClosableEmbedder = (
        open_embedder(embedding) if embedding is not None else NoEmbedder()
    )
    db = Database(args.db or database_path_from_env())
    try:
        sources = open_reference_sources(
            db, embedder, characters.values(), world, warn=args.mode != "fts"
        )
        results = await evaluate_retrieval(
            calibration, characters, sources, mode=args.mode, k=k
        )
    except (CalibrationError, RetrievalEvalError, EmbeddingError) as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        await db.close()
        await embedder.aclose()
    print(report_retrieval(results, baseline=baseline))
    if args.save:
        try:
            save_baseline(args.save, summarize_retrieval(results, file=str(args.file)))
        except RetrievalEvalError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"\n基线已写入 {args.save}")
    return 0


async def _eval_judge(args: argparse.Namespace) -> int:
    import json

    from eidolon.characters import load_characters
    from eidolon.config import (
        CLOUDFLARE_JUDGE_MODELS,
        CloudflareJudgeSettings,
        EmotionSettings,
        judge_from_env,
    )
    from eidolon.judge import judge_thresholds, open_judge, warn_if_uncalibrated
    from eidolon.judge_eval import (
        JudgeEvalError,
        evaluate,
        load_judge_eval,
        only,
        report,
        summarize,
    )

    try:
        characters = load_characters(args.characters or characters_path_from_env())
        judge_eval = load_judge_eval(args.file, characters)
        if args.only:
            judge_eval = only(judge_eval, args.only)
        emotion = EmotionSettings.from_env()
        judge = judge_from_env(args.provider)
        if judge is None:
            raise RuntimeError("环境变量 JEV_API_KEY 未设置（判断模型需要）")
        if args.model:
            if isinstance(judge, CloudflareJudgeSettings) and args.model not in CLOUDFLARE_JUDGE_MODELS:
                raise RuntimeError(
                    f"Cloudflare 的判断模型只能是 {'、'.join(CLOUDFLARE_JUDGE_MODELS)}，而不是 {args.model}"
                )
            judge = replace(judge, model=args.model)
    except (RuntimeError, JudgeEvalError) as e:
        print(e, file=sys.stderr)
        return 1
    warnings = logging.StreamHandler()  # a model without thresholds of its own
    warnings.setFormatter(logging.Formatter("注意：%(message)s"))
    logging.getLogger("eidolon.judge").addHandler(warnings)
    warn_if_uncalibrated(judge.model)
    thresholds = judge_thresholds(judge, emotion)
    model = open_judge(judge)
    try:
        results = await evaluate(judge_eval, characters, model, thresholds)
    finally:
        await model.aclose()
    summary = summarize(results, judge.model, thresholds)
    print(report(results, summary))
    if args.json:
        args.json.write_text(
            json.dumps(results.to_json(summary), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n结果已写入 {args.json}")
    return 0


async def _eval_memory(args: argparse.Namespace) -> int:
    import json
    import tempfile

    from eidolon.characters import load_characters
    from eidolon.config import EmbeddingSettings, LLMSettings, RerankSettings, judge_from_env
    from eidolon.embedding import open_embedder
    from eidolon.judge import judge_thresholds_for, open_judge, warn_if_uncalibrated
    from eidolon.llm.providers import open_llm
    from eidolon.memory_eval import (
        MemoryEvalError,
        MemoryServices,
        evaluate,
        load_memory_eval,
        report,
        summarize,
    )
    from eidolon.rerank import SiliconFlowReranker, thresholds_for

    try:
        characters = load_characters(args.characters or characters_path_from_env())
        memory_eval = load_memory_eval(args.file, characters)
    except (RuntimeError, MemoryEvalError) as e:
        print(e, file=sys.stderr)
        return 1
    try:
        background = LLMSettings.background_from_env()
        embedding = EmbeddingSettings.required_from_env()
        rerank = RerankSettings.from_env()
        if rerank is None:
            raise RuntimeError("环境变量 SILICONFLOW_API_KEY 未设置（重排需要）")
        judge = judge_from_env()
        if judge is None:
            raise RuntimeError("环境变量 JEV_API_KEY 未设置（判断模型需要）")
    except RuntimeError as e:
        print(f"记忆评测要用部署者配置的背景模型、向量化、重排和判断模型：{e}", file=sys.stderr)
        return 1
    warnings = logging.StreamHandler()  # a model without thresholds of its own
    warnings.setFormatter(logging.Formatter("注意：%(message)s"))
    logging.getLogger("eidolon.judge").addHandler(warnings)
    warn_if_uncalibrated(judge.model)
    llm = open_llm(background)
    embedder = open_embedder(embedding)
    reranker = SiliconFlowReranker(rerank.api_key, rerank.model, rerank.base_url)
    judge_model = open_judge(judge)
    services = MemoryServices(
        background_llm=llm,
        embedder=embedder,
        reranker=reranker,
        rerank_thresholds=thresholds_for(rerank),
        judge_model=judge_model,
        judge_thresholds=judge_thresholds_for(judge.model),
    )
    models = {
        "background": background.model, "judge": judge.model, "embedding": embedding.model,
        "rerank": rerank.model,
    }
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as workdir:
            results = await evaluate(
                memory_eval, characters, services, Path(workdir),
                lambda case: print(case, file=sys.stderr, flush=True),
            )
    except MemoryEvalError as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        await llm.aclose()
        await embedder.aclose()
        await reranker.aclose()
        await judge_model.aclose()
    summary = summarize(results, models)
    print(report(results, summary))
    if args.json:
        args.json.write_text(
            json.dumps(results.to_json(summary), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n结果已写入 {args.json}")
    return 0


async def _eval_moments(args: argparse.Namespace) -> int:
    from eidolon.characters import load_characters
    from eidolon.config import ImageSettings, LLMSettings, gpt_image_style_from_env
    from eidolon.llm.providers import open_llm
    from eidolon.moment_eval import (
        MomentEvalError,
        evaluate,
        load_moment_eval,
        render_html,
        summary_line,
    )
    from eidolon.place_pool import PlacePoolError, load_place_pool, places_path
    from eidolon.world import WorldError, load_world, world_path

    if args.runs < 1:
        print("--runs 至少是 1", file=sys.stderr)
        return 1
    try:
        characters_path = args.characters or characters_path_from_env()
        characters = load_characters(characters_path)
        places = load_place_pool(places_path(characters_path), characters)
        world = load_world(world_path(characters_path))
        moment_eval = load_moment_eval(args.file, characters, places, world)
    except (RuntimeError, MomentEvalError, PlacePoolError, WorldError) as e:
        print(e, file=sys.stderr)
        return 1
    try:
        chat = LLMSettings.chat_from_env()
        image = ImageSettings.from_env()
    except RuntimeError as e:
        print(f"朋友圈评测要用部署者配置的对话模型：{e}", file=sys.stderr)
        return 1
    if args.model:
        chat = replace(chat, model=args.model)
    llm = open_llm(chat)
    try:
        results = await evaluate(
            moment_eval, llm, args.runs, image.style if image is not None else "",
            lambda case: print(case, file=sys.stderr, flush=True),
            gpt_style=gpt_image_style_from_env(),
        )
    finally:
        await llm.aclose()
    try:
        args.html.write_text(
            render_html(results, chat.model, args.runs, datetime.now().astimezone()),
            encoding="utf-8",
        )
    except OSError as e:
        print(f"写不了 {args.html}：{e}", file=sys.stderr)
        return 1
    print(f"{summary_line(results)}。结果在 {args.html}")
    return 0


async def _list_users(db: Database, _: argparse.Namespace) -> None:
    store = Store(db)
    users = await store.list_users()
    methods_of = await store.sign_in_methods_of([user.id for user in users])
    for user in users:
        methods = "、".join(
            f"{PROVIDER_LABELS.get(m.provider, m.provider)} {m.display_name}"  # pyright: ignore[reportCallIssue, reportArgumentType]
            f" ({m.provider}:{m.subject})"
            for m in methods_of[user.id]
        ) or "（没有登录方式）"
        state = f"已封禁于 {user.banned_at}" if user.banned_at else "正常"
        if user.ban_note:
            state += f"（备注：{user.ban_note}）"
        print(f"{user.id}\t{user.name}\t{methods}\t创建于 {user.created_at}\t{state}")


async def _ban_user(db: Database, args: argparse.Namespace) -> None:
    await Store(db).set_banned(args.user_id, datetime.now(UTC), args.note or None)
    print(f"已封禁用户 {args.user_id}，并让他在所有设备上退出登录；正在进行的通话会在几秒内挂断")


async def _unban_user(db: Database, args: argparse.Namespace) -> None:
    await Store(db).set_banned(args.user_id, None)
    print(f"已解封用户 {args.user_id}")


async def _user_usage(db: Database, args: argparse.Namespace) -> None:
    await Store(db).get_user(args.user_id)  # NotFound for no such user
    # The limits play no part in looking over what was used.
    day = await UsageLimiter(db, UsageLimits(), utc_now).last_day(args.user_id)
    print(f"用户 {args.user_id} 最近 24 小时的用量（UTC，按小时）：")
    print("时间\t文字回合\t通话\t其中不计入限额的回合\t其中不计入限额的通话")
    for hour, tally in day.hours.items():
        print(f"{hour:%Y-%m-%d %H:00}\t{_tally_columns(tally)}")
    print(f"合计\t{_tally_columns(day.total)}")


def _tally_columns(tally: Tally) -> str:
    return f"{tally.turns}\t{tally.calls}\t{tally.exempt_turns}\t{tally.exempt_calls}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eidolon", description="Eidolon-SC 后端")
    parser.add_argument(
        "--db", type=Path, help="数据库文件（默认取环境变量 EIDOLON_DATABASE_PATH）"
    )
    commands = parser.add_subparsers(dest="command", metavar="命令")
    commands.add_parser("serve", help="启动服务（默认）")
    doctor = commands.add_parser(
        "doctor",
        help="按 .env 逐项试一次各项服务（经代理和直连），说明哪里不对、该怎么改"
        "（后端不用停，也不必在运行）",
    )
    doctor.add_argument("--json", action="store_true", help="结果输出成 JSON，给 Agent 读")

    user = commands.add_parser("user", help="管理用户").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    user.add_parser(
        "list", help="列出所有用户：ID、名字、登录方式（括号里是填进 EIDOLON_ADMINS 的标识）、创建时间、是否已封禁"
    ).set_defaults(run=_list_users)
    ban = user.add_parser("ban", help="封禁用户，并让他在所有设备上退出登录")
    ban.add_argument("user_id", help="用户 ID（见 user list）")
    ban.add_argument("--note", help="封禁的原因，只有管理者看得到（user list 和后台里显示）")
    ban.set_defaults(run=_ban_user)
    unban = user.add_parser("unban", help="解除封禁")
    unban.add_argument("user_id", help="用户 ID（见 user list）")
    unban.set_defaults(run=_unban_user)
    usage = user.add_parser(
        "usage",
        help="查看用户最近 24 小时按小时统计的用量（最近 7 天、30 天的用量在后台的用户详情里看）",
    )
    usage.add_argument("user_id", help="用户 ID（见 user list）")
    usage.set_defaults(run=_user_usage)

    story = commands.add_parser("story", help="管理剧情库").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    import_csv = story.add_parser(
        "import-csv", help="导入 SCTranslationData 格式的剧情 CSV 目录（可重复执行）"
    )
    import_csv.add_argument("directory", type=Path, help="剧情 CSV 所在目录，例如 data/story")
    import_json = story.add_parser(
        "import-json",
        help="导入游戏原始剧本 JSON 目录，补全 SCTranslationData 缺少的剧情（可重复执行）",
    )
    import_json.add_argument(
        "directory",
        type=Path,
        help="剧本 JSON 所在目录；文件路径需含剧本编号，如 produce_events/100100101.json",
    )
    sync = story.add_parser(
        "sync",
        help="导入 SCTranslationData 的汉化版，再从 ShinyColorsDB 镜像补齐缺少的卡牌剧情、培育剧情和活动剧情"
        "（可重复执行；镜像连不上时退出码为 2）",
    )
    sync.add_argument(
        "--story",
        type=Path,
        help="SCTranslationData 的剧情目录（默认取环境变量 EIDOLON_STORY_PATH）",
    )
    sync.add_argument(
        "--cache",
        type=Path,
        help="镜像剧本的本地缓存目录（默认取环境变量 EIDOLON_MIRROR_CACHE_PATH），不要放进仓库",
    )
    sync.add_argument(
        "--idol",
        type=int,
        action="append",
        help="只从镜像同步这位偶像的卡牌和相册，不同步活动剧情（镜像 API 的偶像编号，例如 1 是櫻木真乃），可重复",
    )
    sync.add_argument(
        "--events",
        type=Path,
        help="活动名对照表（默认取环境变量 EIDOLON_EVENT_NAMES_PATH；默认的文件不存在时活动用占位名）",
    )
    sync.add_argument(
        "--game-catalog",
        type=Path,
        help="npm run game:catalog 保存的游戏目录（默认取环境变量 EIDOLON_GAME_CATALOG_PATH，没有时是 "
        "../corpus/game/catalog.json）；3 天内更新过时卡牌和剧情标题先取自它，ShinyColorsDB 补上它没有的；"
        "对照表和 SCTranslationData 都没有名字的活动用它的活动名",
    )
    for command in (import_csv, import_json, sync):
        command.add_argument(
            "--characters",
            type=Path,
            help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
        )

    world = commands.add_parser("world", help="管理世界设定").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    world_sync = world.add_parser(
        "sync",
        help="从 im@sparql 和官方组合页导入偶像、组合、社长和事务员，从 Lantis（和 ふじわらはじめ）导入唱片和歌曲，"
        "从偶像大师官方门户和旧官方站导入演出、从 wikiwiki 导入逐日出演者，"
        "写入角色配置旁边的 world.json，"
        "并打印导入报告（任何来源失败时不改动旧文件）",
    )
    world_sync.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件，资料写在它旁边（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )

    character = commands.add_parser("character", help="管理角色").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    draft = character.add_parser(
        "draft-sheet", help="用后台模型根据角色出场的剧情生成人设初稿，写入人设文件"
    )
    draft.add_argument("character_id", help="角色标识，例如 mano")
    draft.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )
    draft.add_argument(
        "--output",
        type=Path,
        help="写到这个文件，而不是角色配置里的人设文件（例如在人设目录只读的容器里）",
    )
    draft.add_argument("--force", action="store_true", help="覆盖已经校对过的人设")
    draft.add_argument(
        "--budget",
        type=int,
        help="每次请求后台模型最多带多少字的剧情素材（默认 40000，至少 1000），超出时分批总结",
    )

    stand = commands.add_parser("stand", help="同步立绘素材").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    fetch = stand.add_parser(
        "fetch",
        help="从 ShinyColorsDB 为配了 idol_id 的角色拉取还没有的私服和演出服，存进整理目录的 source/（可重复执行）",
    )
    outfits = stand.add_parser(
        "outfits",
        help="从拉取到的立绘为配了 idol_id 的角色生成衣装清单，写进整理目录的 outfits/<idol_id>.json（可重复执行）",
    )
    fetch.add_argument(
        "--game-catalog",
        type=Path,
        help="npm run game:catalog 保存的游戏目录（默认取环境变量 EIDOLON_GAME_CATALOG_PATH，没有时是 "
        "../corpus/game/catalog.json）；3 天内更新过时衣装先取自它，ShinyColorsDB 补上它没有的",
    )
    for command in (fetch, outfits):
        command.add_argument(
            "--characters",
            type=Path,
            help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
        )
    upload = stand.add_parser(
        "upload",
        help="把衣装清单列出的立绘文件、缩略图和衣装清单上传到 S3 兼容的存储桶，内容没变的不重复上传"
        "（存储桶的地址和密钥取环境变量 EIDOLON_STAND_S3_*）",
    )
    for command in (fetch, outfits, upload):
        command.add_argument(
            "--build",
            type=Path,
            help="拉取的立绘、衣装清单和缩略图的整理目录（默认取环境变量 EIDOLON_STAND_BUILD_PATH，没有时是 ../corpus/stand），"
            "不要放进仓库",
        )

    bar = commands.add_parser("bar", help="管理酒吧的音频").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    bar_upload = bar.add_parser(
        "upload",
        help="按角色配置旁边的 bar_audio.json，把原版的曲目和音效从本机的原版提取目录上传到立绘的存储桶"
        "（EIDOLON_STAND_S3_*）的 bar/ 下，内容没变的不重复上传，最后写 bar/manifest.json"
        "（可重复执行；存储桶出错时退出码为 2，有找不到的文件时为 3）",
    )
    bar_upload.add_argument("audio", type=Path, help="本机原版提取目录里的 audio/，不要放进仓库")
    bar_upload.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH），曲目表和音效清单在它旁边",
    )

    letter_music = commands.add_parser("letter-music", help="管理信的配乐").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    letter_music_upload = letter_music.add_parser(
        "upload",
        help="按角色配置旁边的 letter_music.toml，把目录里每个场合的配乐上传到立绘的存储桶"
        "（EIDOLON_STAND_S3_*）的 letters/music/ 下，内容没变的不重复上传"
        "（可重复执行；存储桶出错时退出码为 2，有找不到的文件时为 3）",
    )
    letter_music_upload.add_argument("music", type=Path, help="配乐所在的目录，不要放进仓库")
    letter_music_upload.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH），配乐清单在它旁边",
    )

    reading = commands.add_parser("reading", help="管理读音").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    reading_draft = reading.add_parser(
        "draft",
        help="从人设开头的「名字（せい めい）」和世界设定生成角色配置旁边的读音文件 readings.toml 的初稿；"
        "已有文件时只给音素为空的条目补上音素、补进文件里还没有的角色和组合，已有音素的条目不动"
        "（要用开发依赖：uv run eidolon reading draft）",
    )
    reading_draft.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )

    greeting = commands.add_parser("greeting", help="管理落地页的招呼和开场白").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    greeting_upload = greeting.add_parser(
        "upload",
        help="用每位角色的音色和部署者的语音合成 key（FISH_AUDIO_API_KEY、FISH_AUDIO_MODEL）把角色配置里的招呼和开场白合成为 mp3，"
        "上传到立绘的存储桶（EIDOLON_STAND_S3_*）的 greetings/、call-openers/ 下，并删掉旧版本和配置里已经没有的；"
        "只合成存储桶里还没有的（可重复执行；存储桶列不出来时退出码为 2，有没上传完的时为 3）",
    )
    greeting_upload.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )

    evaluation = commands.add_parser("eval", help="评估检索和判断效果").add_subparsers(
        dest="action", required=True, metavar="操作"
    )
    rerank = evaluation.add_parser(
        "rerank",
        help="用校准数据集对着本地的剧情库打印重排分数分布，用来定重排阈值",
    )
    rerank.add_argument(
        "--model", help="重排模型（默认取环境变量 RERANK_MODEL），例如 Qwen/Qwen3-Reranker-0.6B"
    )
    rerank.add_argument(
        "--file",
        type=Path,
        default=Path("eval/rerank-calibration.toml"),
        help="校准数据集（默认 eval/rerank-calibration.toml）",
    )
    rerank.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )

    retrieval = evaluation.add_parser(
        "retrieval",
        help="不调重排服务，直接在本地库上评测候选召回率（Recall@k）与 MRR，支持保存或对比基线",
    )
    retrieval.add_argument(
        "--mode",
        choices=["vector", "fts", "hybrid"],
        default="vector",
        help="召回模式：vector（纯向量）、fts（纯 FTS5 全文）或 hybrid（RRF 混合，默认 vector）",
    )
    retrieval.add_argument(
        "--k",
        type=int,
        default=None,
        help="每个来源取前多少条候选（默认取 CANDIDATES_PER_SOURCE）",
    )
    retrieval.add_argument(
        "--file",
        type=Path,
        default=Path("eval/rerank-calibration.toml"),
        help="校准数据集（默认 eval/rerank-calibration.toml）",
    )
    retrieval.add_argument(
        "--db",
        type=Path,
        default=argparse.SUPPRESS,
        help="数据库文件（默认取环境变量 EIDOLON_DATABASE_PATH）",
    )
    retrieval.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )
    retrieval.add_argument("--save", type=Path, help="把召回评测结果写成 JSON 基线文件")
    retrieval.add_argument("--compare", type=Path, help="与已保存的 JSON 基线文件逐项对比")

    judge = evaluation.add_parser(
        "judge",
        help="用判断模型的 eval 集逐条问判断模型，打印准确率和概率分布，用来定阈值、比较各家模型",
    )
    judge.add_argument(
        "--provider",
        choices=JUDGE_PROVIDERS,
        help="判断模型的服务商（默认取环境变量 JUDGE_PROVIDER），方便同一份配置轮流跑",
    )
    judge.add_argument(
        "--model",
        help="判断模型（默认取环境变量 JEV_MODEL 或 CLOUDFLARE_JUDGE_MODEL），"
        "例如 typesafe/jev-1.13、clef、clef-flash",
    )
    judge.add_argument(
        "--file",
        type=Path,
        default=Path("eval/judge.toml"),
        help="判断模型的 eval 集（默认 eval/judge.toml）",
    )
    judge.add_argument(
        "--only",
        choices=["retrieval", "emotion", "affinity", "photo", "considerate"],
        action="append",
        help="只跑这一类用例（可以写几次，默认全跑），例如 --only photo",
    )
    judge.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )
    judge.add_argument("--json", type=Path, help="把逐条结果和汇总写成 JSON 文件，方便对比")

    memory = evaluation.add_parser(
        "memory",
        help="用记忆评测集按真实回合的路径跑提炼和召回，按题型打印通过数，用来和提交的基线比较"
        "（用部署者配置的背景模型、向量化、重排和判断模型，记忆写在临时数据库里）",
    )
    memory.add_argument(
        "--file",
        type=Path,
        default=Path("eval/memory.toml"),
        help="记忆评测集（默认 eval/memory.toml）",
    )
    memory.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )
    memory.add_argument(
        "--json", type=Path, help="把逐条结果和汇总写成 JSON 文件（基线就是这样提交的）"
    )

    moments = evaluation.add_parser(
        "moments",
        help="用朋友圈评测集的场景让对话模型逐个写动态和回复，连同配图清洗后的 tag 串写进 HTML，"
        "格式坏了、超字数这类机器标出来，读起来怎样由人读（用部署者的对话模型，不真的生图）",
    )
    moments.add_argument("--html", type=Path, required=True, help="写成哪个 HTML 文件")
    moments.add_argument(
        "--file",
        type=Path,
        default=Path("eval/moments.toml"),
        help="朋友圈评测集（默认 eval/moments.toml）",
    )
    moments.add_argument("--model", help="换一个对话模型（默认取环境变量 CHAT_LLM_MODEL）")
    moments.add_argument("--runs", type=int, default=1, help="每个场景跑几遍（默认 1）")
    moments.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )

    backup = commands.add_parser(
        "backup",
        help="把数据库压缩、用 age 公钥加密后备份到私有的存储桶，并删掉过了保留期（默认 30 天）的备份，"
        "最新的一份总是保留（存储桶、公钥和保留期取环境变量 EIDOLON_BACKUP_*；"
        "导出失败退出码为 2，上传失败为 3，删除过期备份失败为 4，上一次备份还没结束为 6）",
    )
    backup.add_argument(
        "--source",
        choices=["manual", "cron"],
        default="manual",
        help="谁发起的这次备份，记进备份记录、显示在看板上（默认 manual；主机上的 cron 传 cron）",
    )

    restore = commands.add_parser(
        "restore",
        help="用在自己电脑上解密好的备份（.db 或 .db.gz）替换数据库，要先停后端"
        "（服务器上用 deploy/db-restore.sh）；文件损坏、不是 SQLite 或者不是本项目的数据库时什么都不动，"
        "退出码为 1",
    )
    restore.add_argument("file", type=Path, help="解密后的备份文件，压缩的和解压后的都行")
    restore.add_argument(
        "--check",
        action="store_true",
        help="只检查文件、报出用户数，不替换（不用停后端；deploy/db-restore.sh 先这样检查一遍）",
    )

    reembed = commands.add_parser(
        "reembed",
        help="换了向量化服务、模型或维度后，用库里的原文重新向量化剧情库、角色资料、歌曲唱片和演出、记忆"
        "（可中断、可重复执行；服务不必停止）",
    )
    reembed.add_argument(
        "--characters",
        type=Path,
        help="角色配置文件（默认取环境变量 EIDOLON_CHARACTERS_PATH）",
    )
    return parser


if __name__ == "__main__":
    sys.exit(main())

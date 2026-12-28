import asyncio
import contextlib
import datetime
import html
import io
import os
import re
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

import orjson
from bilibili_api.login_v2 import QrCodeLogin, QrCodeLoginChannel, QrCodeLoginEvents
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    MessageEntity,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    Update,
)
from telegram.constants import ChatAction, ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    ChosenInlineResultHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

from ...model import ParsedContent
from ...provider import ProviderRegistry
from ...provider.bilibili.credential import credentialFactory
from ...provider.bilibili.urls import is_bilibili_link
from ...provider.ytdlp import (
    YtDlpException,
    check_ytdlp_updates,
    clear_youtube_oauth,
    extract_generic_urls,
    format_error_with_cookies_hint,
    get_active_ytdlp_info,
    has_dedicated_extractor,
    is_supported_url,
    load_youtube_oauth,
    looks_like_media_url,
    poll_device_token,
    request_device_code,
    requires_cookies_hint,
    reset_ytdlp_persistent,
    save_youtube_oauth,
    update_ytdlp_persistent,
)
from ...provider.ytdlp.oauth import OAuthSlowDownError, YouTubeOAuthError
from ...storage import db_close, db_context, db_init
from ...storage.cache import RedisCache, clear_all_cache
from ...storage.models import TelegramFileCache
from ...uploader.download import LOCAL_MEDIA_FILE_PATH, dash_merged_filename
from ...utils import escape_markdown, get_filename, logger
from .formatting import format_caption_for_telegram
from .inline import (
    INLINE_CANCEL_CALLBACK_PREFIX,
    PendingInlineStore,
    answer_inline_query,
    build_article_fallback,
    build_inline_placeholder_result,
    build_inline_progress_markup,
    build_media_inline_results,
    has_cached_media,
    should_use_progressive_inline,
)
from .uploader import DOCUMENT_CACHE_PREFIX, TelegramUploadQueueManager, TelegramUploadTask

BILIBILI_URL_REGEX = (
    r"(?i)(?:https?://)?[\w\.]*?(?:bilibili(?:bb)?\.com|(?:b23(?:bb)?|acg)\.tv|bili2?2?3?3?\.cn)"
    r"[A-Za-z0-9\-._~:/?#\[\]@!$&'*+,;=%]*|BV[A-Za-z0-9]{10}|(?<![A-Za-z0-9])(?:av|ep|ss)\d+(?![A-Za-z0-9])"
)
_BARE_DOMAIN_TLDS = "com|net|org|tv|be|cn|io|me|gg|jp|co|cc|fm|ly|im|so|app|video|live|social|moe|ink|to|re|is|it|ru|de|uk|fr|kr|tw|hk|sg"
GENERIC_URL_REGEX = rf"(?i)(?:https?://\S+|(?<![A-Za-z0-9@./:-])(?:[A-Za-z0-9-]+\.)+(?:{_BARE_DOMAIN_TLDS})/\S+)"
_TRAILING_URL_PUNCTUATION = ".,;:!?)]}>\"'。，；：！？）】》」』、"
_AUTO_MEDIA_MIRROR_HOSTS = (
    "vxtwitter.com",
    "fxtwitter.com",
    "fixupx.com",
    "twittpr.com",
    "ddinstagram.com",
    "v.douyin.com",
    "xhslink.com",
    "threads.net",
)
BILIBILI_SHARE_URL_REGEX = r"(?i)【.*】 https://[\w\.]*?(?:bilibili\.com|b23\.tv|bili2?2?3?3?\.cn)\S+"

SOURCE_CODE_MARKUP = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton(
                text="Media Feed Bot · 源代码",
                url="https://github.com/smounives/media-feed-bot",
            )
        ]
    ]
)


def _get_env_int(name: str, default: int = 0) -> int:
    raw_value = os.environ.get(name, str(default))
    try:
        return max(0, int(raw_value))
    except ValueError:
        logger.warning(f"{name} 配置无效: {raw_value}")
        return default


def _get_request_limit_config() -> tuple[int, int]:
    return _get_env_int("REQUEST_LIMIT_COUNT"), _get_env_int("REQUEST_LIMIT_TTL")


def _get_admin_user_id() -> int | None:
    """Read the single Telegram user ID allowed to use administrative commands."""
    raw = os.environ.get("ADMIN_USER_ID", "")
    try:
        return int(raw) if raw else None
    except ValueError:
        logger.warning(f"管理员用户 ID 配置无效: {raw!r}")
        return None


def _is_admin(update: Update) -> bool:
    user = update.effective_user
    admin_user_id = _get_admin_user_id()
    return user is not None and admin_user_id is not None and user.id == admin_user_id


async def login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a Bilibili QR code to the configured administrator and wait for login."""
    message = update.effective_message
    if message is None:
        return

    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    if not _is_admin(update):
        if _get_admin_user_id() is None and update.effective_user is not None:
            await message.reply_text(
                f"你的 Telegram 用户 ID 是：{update.effective_user.id}\n"
                "请将此 ID 配置到环境变量 ADMIN_USER_ID 后重启 Bot。"
            )
        return

    old_task: asyncio.Task | None = context.bot_data.get("bilibili_login_task")
    if old_task and not old_task.done():
        old_task.cancel()

    # The web QR endpoint can report DONE without including SESSDATA in its
    # redirect URL.  The TV endpoint returns the cookie list directly.
    qr_login = QrCodeLogin(platform=QrCodeLoginChannel.TV)
    try:
        await qr_login.generate_qrcode()
        picture = qr_login.get_qrcode_picture()
        image = io.BytesIO(picture.content)
        image.name = "bilibili-login.png"
        await message.reply_photo(photo=image, caption="请使用哔哩哔哩客户端扫描二维码登录（二维码有效期约 3 分钟）。")
    except Exception:
        logger.exception("生成 Bilibili 登录二维码失败")
        await message.reply_text("生成登录二维码失败，请稍后重试")
        return

    async def wait_for_login() -> None:
        try:
            while True:
                await asyncio.sleep(3)
                state = await qr_login.check_state()
                if state is QrCodeLoginEvents.DONE:
                    await credentialFactory.set(qr_login.get_credential())
                    await message.reply_text("Bilibili 扫码登录成功，凭证已更新。")
                    return
                if state is QrCodeLoginEvents.TIMEOUT:
                    await message.reply_text("登录二维码已过期，请重新发送 /login。")
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("轮询 Bilibili 扫码登录状态失败")
            await message.reply_text("扫码登录失败，请重新发送 /login。")

    context.bot_data["bilibili_login_task"] = context.application.create_task(wait_for_login())


async def _reply_plain(message: Message, text: str) -> Message:
    """Reply with plain text safely when application Defaults use MarkdownV2."""
    return await message.reply_text(html.escape(text), parse_mode=ParseMode.HTML)


async def ytlogin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """SmartTube-style YouTube TV OAuth2 login via yt.be/activate (admin private chat only)."""
    message = update.effective_message
    if message is None or message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    if not _is_admin(update):
        if _get_admin_user_id() is None and update.effective_user is not None:
            await _reply_plain(
                message,
                f"你的 Telegram 用户 ID 是：{update.effective_user.id}\n"
                "请将此 ID 配置到环境变量 ADMIN_USER_ID 后重启 Bot。",
            )
        return

    arg = context.args[0].strip().lower() if context.args else ""

    if arg == "clear":
        old_task: asyncio.Task | None = context.bot_data.get("youtube_login_task")
        if old_task and not old_task.done():
            old_task.cancel()
        if clear_youtube_oauth():
            await _reply_plain(message, "已清除本地保存的 YouTube TV OAuth 凭证。")
        else:
            await _reply_plain(message, "当前未保存任何 YouTube 登录凭证。")
        return

    if arg == "status":
        oauth_data = load_youtube_oauth()
        if oauth_data is not None:
            exp_ts = float(oauth_data.get("expires_at") or 0)
            exp_str = datetime.datetime.fromtimestamp(exp_ts).strftime("%Y-%m-%d %H:%M:%S") if exp_ts else "未知"
            state = "有效" if exp_ts > time.time() else "将在下次请求时自动刷新"
            await _reply_plain(
                message,
                f"✅ YouTube TV OAuth：已授权（Access Token {state}，当前过期时间：{exp_str}）",
            )
        else:
            await _reply_plain(message, "⚪ YouTube TV OAuth：未配置（发送 /ytlogin 通过 yt.be/activate 授权）")
        return

    old_task = context.bot_data.get("youtube_login_task")
    if old_task and not old_task.done():
        old_task.cancel()

    try:
        session = await request_device_code()
    except Exception as err:
        logger.exception(f"申请 YouTube TV OAuth 激活码失败: {err}")
        await _reply_plain(message, f"获取 YouTube 激活码失败，请稍后重试：{err}")
        return

    user_code = session["user_code"]
    verification_url = session.get("verification_url") or "https://www.google.com/device"
    expires_min = max(1, int(session.get("expires_in", 1800)) // 60)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(text="🔗 打开 yt.be/activate", url="https://yt.be/activate")]])
    prompt_msg = await message.reply_text(
        "📺 <b>YouTube TV 设备授权登录</b>\n\n"
        '1. 在浏览器打开 <a href="https://yt.be/activate">yt.be/activate</a>'
        f'（或 <a href="{html.escape(verification_url)}">{html.escape(verification_url)}</a>）\n'
        "2. 登录你的 YouTube 账号（建议小号）并输入下方验证码（点击可复制）：\n\n"
        f"<code>{html.escape(user_code)}</code>\n\n"
        f"⏳ 验证码有效期约 {expires_min} 分钟，Bot 正在后台等待授权完成...\n"
        "💡 管理命令：/ytlogin status 查看状态 · /ytlogin clear 清除凭证",
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
    )

    async def wait_for_youtube_login() -> None:
        interval = max(3, int(session.get("interval") or 5))
        deadline = time.monotonic() + int(session.get("expires_in") or 1800)
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(interval)
                try:
                    token_data = await poll_device_token(session)
                except OAuthSlowDownError:
                    interval += 5
                    continue
                if token_data is not None:
                    save_youtube_oauth(token_data)
                    logger.info("管理员完成了 YouTube TV OAuth 授权登录")
                    with contextlib.suppress(Exception):
                        await prompt_msg.edit_text(
                            "✅ <b>YouTube TV OAuth 授权登录成功！</b>\n凭证已安全保存并支持自动刷新 Token。",
                            parse_mode=ParseMode.HTML,
                        )
                    return
            await _reply_plain(message, "⌛ YouTube 授权码已过期，请重新发送 /ytlogin。")
        except asyncio.CancelledError:
            raise
        except YouTubeOAuthError as err:
            logger.warning(f"YouTube OAuth 授权失败: {err}")
            await _reply_plain(message, f"❌ YouTube 授权失败：{err}")
        except Exception as err:
            logger.exception(f"轮询 YouTube OAuth 登录状态失败: {err}")
            await _reply_plain(message, "YouTube 授权轮询异常，请重新发送 /ytlogin。")

    context.bot_data["youtube_login_task"] = context.application.create_task(wait_for_youtube_login())


def _build_ytdlp_menu_text(info: dict, extra_status: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Build HTML status card and inline keyboard for /ytdlp admin menu."""
    active_ver = html.escape(str(info.get("active_version") or "unknown"))
    source_label = "持久化热更新" if info.get("is_persisted_active") else "容器内置镜像"
    bundled_ver = html.escape(str(info.get("bundled_version") or "unknown"))
    persisted_ver = html.escape(str(info.get("persisted_version") or "无"))
    ejs_ver = html.escape(str(info.get("ejs_version") or "unknown"))
    deno_ver = html.escape(str(info.get("deno_version") or "未安装"))
    persist_dir = html.escape(str(info.get("persist_dir") or ""))

    lines = [
        "<b>🧰 yt-dlp 持久化更新管理</b>",
        "",
        f"• 当前生效版本：<code>{active_ver}</code>（{source_label}）",
        f"• 容器内置版本：<code>{bundled_ver}</code>",
        f"• 持久化版本：<code>{persisted_ver}</code>",
        f"• yt-dlp-ejs：<code>{ejs_ver}</code>",
        f"• Deno：<code>{deno_ver}</code>",
        f"• 持久化目录：<code>{persist_dir}</code>",
    ]
    if extra_status:
        lines.extend(["", html.escape(extra_status)])

    row1 = [
        InlineKeyboardButton("🔍 检查最新版本", callback_data="ytdlp:check"),
        InlineKeyboardButton("⬆️ 更新并持久化", callback_data="ytdlp:update"),
    ]
    row2 = [InlineKeyboardButton("🔄 刷新状态", callback_data="ytdlp:refresh")]
    if info.get("is_persisted_active"):
        row2.insert(0, InlineKeyboardButton("♻️ 恢复内置版本", callback_data="ytdlp:reset"))

    return "\n".join(lines), InlineKeyboardMarkup([row1, row2])


def _format_ytdlp_check_status(check_res: dict) -> str:
    ytdlp_flag = "有新版本可用" if check_res.get("has_ytdlp_update") else "已是最新"
    ejs_flag = "有新版本可用" if check_res.get("has_ejs_update") else "已是最新"
    return (
        f"PyPI 检查结果：\n"
        f"• yt-dlp：{check_res.get('active_version')} → {check_res.get('latest_version')}（{ytdlp_flag}）\n"
        f"• yt-dlp-ejs：{check_res.get('ejs_version')} → {check_res.get('latest_ejs_version')}（{ejs_flag}）"
    )


async def ytdlp_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only /ytdlp command for checking and persisting yt-dlp updates."""
    message = update.effective_message
    if message is None or message.chat.type != ChatType.PRIVATE:
        return

    if not _is_admin(update):
        if _get_admin_user_id() is None and update.effective_user is not None:
            await _reply_plain(
                message,
                f"你的 Telegram 用户 ID 是：{update.effective_user.id}\n"
                "请将此 ID 配置到环境变量 ADMIN_USER_ID 后重启 Bot。",
            )
        return

    arg = context.args[0].strip().lower() if context.args else ""
    extra_status = ""
    if arg == "check":
        try:
            check_res = await check_ytdlp_updates()
            extra_status = _format_ytdlp_check_status(check_res)
        except Exception as err:
            logger.warning(f"检查 yt-dlp 更新失败: {err}")
            extra_status = f"❌ 检查更新失败：{err}"
    elif arg == "update":
        progress_msg = await _reply_plain(message, "⏳ 正在从 PyPI 检查并持久化更新 yt-dlp...")
        try:
            res = await update_ytdlp_persistent()
            extra_status = str(res.get("message") or "")
        except Exception as err:
            logger.exception(f"持久化更新 yt-dlp 失败: {err}")
            extra_status = f"❌ 更新失败：{err}"
        text, markup = _build_ytdlp_menu_text(get_active_ytdlp_info(), extra_status)
        await progress_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return
    elif arg == "reset":
        try:
            res = await reset_ytdlp_persistent()
            extra_status = str(res.get("message") or "")
        except Exception as err:
            logger.exception(f"恢复 yt-dlp 内置版本失败: {err}")
            extra_status = f"❌ 重置失败：{err}"

    text, markup = _build_ytdlp_menu_text(get_active_ytdlp_info(), extra_status)
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def ytdlp_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button callbacks for /ytdlp admin menu."""
    query = update.callback_query
    if query is None:
        return

    msg = query.message
    if not _is_admin(update) or msg is None or msg.chat.type != ChatType.PRIVATE:
        await query.answer("仅管理员可操作", show_alert=True)
        return

    async def _safe_edit(text: str, markup: InlineKeyboardMarkup) -> None:
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except BadRequest as err:
            if "message is not modified" not in err.message.lower():
                raise

    action = (query.data or "").split(":", 1)[-1]
    if action == "refresh":
        await query.answer("状态已刷新")
        text, markup = _build_ytdlp_menu_text(get_active_ytdlp_info())
        await _safe_edit(text, markup)
        return

    if action == "check":
        await query.answer("正在检查 PyPI 最新版本...")
        try:
            check_res = await check_ytdlp_updates()
            extra_status = _format_ytdlp_check_status(check_res)
        except Exception as err:
            logger.warning(f"检查 yt-dlp 更新失败: {err}")
            extra_status = f"❌ 检查更新失败：{err}"
        text, markup = _build_ytdlp_menu_text(get_active_ytdlp_info(), extra_status)
        await _safe_edit(text, markup)
        return

    if action == "update":
        await query.answer("正在下载并持久化更新 yt-dlp...")
        loading_text, loading_markup = _build_ytdlp_menu_text(
            get_active_ytdlp_info(),
            "⏳ 正在从 PyPI 下载并校验 SHA256...",
        )
        await _safe_edit(loading_text, loading_markup)
        try:
            res = await update_ytdlp_persistent()
            extra_status = str(res.get("message") or "")
        except Exception as err:
            logger.exception(f"持久化更新 yt-dlp 失败: {err}")
            extra_status = f"❌ 更新失败：{err}"
        text, markup = _build_ytdlp_menu_text(get_active_ytdlp_info(), extra_status)
        await _safe_edit(text, markup)
        return

    if action == "reset":
        await query.answer("正在恢复容器内置版本...")
        try:
            res = await reset_ytdlp_persistent()
            extra_status = str(res.get("message") or "")
        except Exception as err:
            logger.exception(f"恢复 yt-dlp 内置版本失败: {err}")
            extra_status = f"❌ 重置失败：{err}"
        text, markup = _build_ytdlp_menu_text(get_active_ytdlp_info(), extra_status)
        await _safe_edit(text, markup)
        return

    await query.answer("未知操作")


def _format_rate_limit_ttl(ttl_seconds: int) -> str:
    if ttl_seconds <= 0:
        return "稍后"
    hours, remainder = divmod(ttl_seconds, 3600)
    minutes = remainder // 60
    if hours:
        return f"{hours} 小时 {minutes} 分钟后"
    if minutes:
        return f"{minutes} 分钟后"
    return f"{ttl_seconds} 秒后"


async def check_request_limit(user_id: int | str) -> tuple[bool, int, int]:
    limit_count, limit_ttl = _get_request_limit_config()
    if limit_count <= 0 or limit_ttl <= 0:
        return True, 0, 0

    cache = RedisCache()
    key = f"request_limit:{limit_ttl}:{user_id}"
    count = await cache.incr(key)
    ttl = await cache.ttl(key)
    if count == 1 or ttl < 0:
        await cache.expire(key, limit_ttl)
        ttl = limit_ttl

    remaining = max(0, limit_count - count)
    return count <= limit_count, remaining, max(0, ttl)


async def check_message_request_limit(message: Message, reply_on_limit: bool = True) -> bool:
    user_id = message.from_user.id if message.from_user else message.chat.id
    allowed, _remaining, ttl = await check_request_limit(user_id)
    if allowed:
        return True
    if reply_on_limit:
        await message.reply_text(f"请求次数已达到上限，请 {_format_rate_limit_ttl(ttl)} 再试")
    logger.info(f"请求被限流: 用户 {user_id}")
    return False


async def get_description(context: ContextTypes.DEFAULT_TYPE) -> str:
    bot_me = await context.bot.get_me()
    local_mode = bool(os.environ.get("LOCAL_MODE", False))
    limit_hint = "单文件最大 2GB" if local_mode else "图片小于 10MB，视频/音频小于 50MB"
    description: str = (
        f"欢迎使用 *Media Feed Bot* \\(@{escape_markdown(bot_me.username or '')}\\)！\n"
        f"支持 Bilibili 原生解析，以及 yt\\-dlp 支持的所有主流视频与音频网站（YouTube、X/Twitter、TikTok、Instagram、SoundCloud、Twitch 等）。\n"
        f"常用命令：`/parse` 解析、`/video 720P <链接>` 指定清晰度、`/audio <链接>` 仅提取音频、`/file <链接>` 原文件、`/cover <链接>` 封面。\n"
        f"Inline 模式限制：仅支持单条媒体/预览，缓存命中后可秒发。\n"
        f"上传限制：{escape_markdown(limit_hint)}。"
    )
    return description


def _strip_url_trailing_punct(url: str) -> str:
    while url and url[-1] in _TRAILING_URL_PUNCTUATION:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def _is_auto_media_url(url: str) -> bool:
    if has_dedicated_extractor(url) or looks_like_media_url(url):
        return True
    try:
        candidate = url if "://" in url else f"https://{url}"
        host = (urlsplit(candidate).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    return any(host == h or host.endswith(f".{h}") for h in _AUTO_MEDIA_MIRROR_HOSTS)


def _extract_entity_text(text: str, entity: MessageEntity) -> str:
    offset = getattr(entity, "offset", None)
    length = getattr(entity, "length", None)
    if not text or not isinstance(offset, int) or not isinstance(length, int) or offset < 0 or length <= 0:
        return ""
    try:
        utf16 = text.encode("utf-16-le")
        return utf16[offset * 2 : (offset + length) * 2].decode("utf-16-le", errors="ignore")
    except Exception:
        return text[offset : offset + length]


def _extract_command_name(text: str | None) -> str:
    if not text:
        return ""
    first = text.lstrip().split(None, 1)[0]
    if not first.startswith("/"):
        return ""
    return first.split("@", 1)[0].lower()


def _filter_url_candidates(raw_candidates: list[str], *, filter_group_auto: bool = False) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for candidate in raw_candidates:
        cleaned = _strip_url_trailing_punct(candidate.strip())
        if not cleaned or cleaned in seen:
            continue
        if is_bilibili_link(cleaned):
            seen.add(cleaned)
            urls.append(cleaned)
            continue
        if not is_supported_url(cleaned):
            continue
        if filter_group_auto and not _is_auto_media_url(cleaned):
            continue
        seen.add(cleaned)
        urls.append(cleaned)
    return urls


def _extract_urls_from_text(text: str, *, filter_group_auto: bool = False) -> list[str]:
    if not text:
        return []
    raw_candidates: list[str] = []
    raw_candidates.extend(re.findall(BILIBILI_URL_REGEX, text))
    raw_candidates.extend(extract_generic_urls(text))
    return _filter_url_candidates(raw_candidates, filter_group_auto=filter_group_auto)


def _extract_urls_from_message(message: Message, *, filter_group_auto: bool = False) -> list[str]:
    text = message.text or message.caption or ""
    raw_candidates: list[str] = []
    raw_candidates.extend(re.findall(BILIBILI_URL_REGEX, text))
    raw_candidates.extend(extract_generic_urls(text))

    for entity in (*(message.entities or ()), *(message.caption_entities or ())):
        if entity.url:
            raw_candidates.extend(re.findall(BILIBILI_URL_REGEX, entity.url))
            raw_candidates.extend(extract_generic_urls(entity.url))
        elif entity.type == MessageEntity.URL:
            snippet = _extract_entity_text(text, entity)
            if snippet:
                raw_candidates.append(snippet)

    return _filter_url_candidates(raw_candidates, filter_group_auto=filter_group_auto)


def message_to_urls_sync(message: Message, bot_username: str, bot_first_name: str) -> list[str]:
    """Extract Bilibili and supported external media URLs from a message (sync helper)."""
    return _extract_urls_from_message(message, filter_group_auto=False)


async def message_to_urls(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    filter_group_auto: bool = False,
    include_reply: bool = False,
) -> tuple[Message | None, list[str]]:
    """Extract message and media URLs from an update, filtering bot's own forwards."""
    message = update.message or update.channel_post
    if message is None:
        return message, []

    if isinstance(message.forward_origin, MessageOriginUser):
        if (
            message.forward_origin.sender_user.is_bot
            and message.forward_origin.sender_user.username == context.bot.username
        ):
            return message, []
    elif isinstance(message.forward_origin, MessageOriginHiddenUser):
        if message.forward_origin.sender_user_name == context.bot.first_name:
            return message, []
    elif isinstance(message.forward_origin, MessageOriginChat):
        if message.forward_origin.author_signature == context.bot.first_name:
            return message, []
    elif isinstance(message.forward_origin, MessageOriginChannel):
        if message.forward_origin.author_signature == context.bot.first_name:
            return message, []
        if getattr(message, "is_automatic_forward", False):
            try:
                self_user = await message.forward_origin.chat.get_member(context.bot.id)
                if self_user.status == "administrator":
                    return message, []
            except Exception:
                logger.debug("Failed to check channel admin status")

    urls = _extract_urls_from_message(message, filter_group_auto=filter_group_auto)
    if not urls and include_reply and getattr(message, "reply_to_message", None) is not None:
        urls = _extract_urls_from_message(message.reply_to_message, filter_group_auto=False)
    return message, urls


_PLAYLIST_PAGE_SIZE = 8
_PLAYLIST_MENU_TTL = 3600
_PLAYLIST_MENU_PREFIX = "playlist_menu:"


async def _save_playlist_menu(context: ContextTypes.DEFAULT_TYPE, menu_id: str, menu: dict) -> None:
    store: dict[str, dict] = context.bot_data.setdefault("playlist_menus", {})
    if len(store) >= 500:
        oldest = sorted(store, key=lambda k: float(store[k].get("created_at") or 0))[:100]
        for k in oldest:
            store.pop(k, None)
    store[menu_id] = menu
    try:
        serializable = {k: v for k, v in menu.items() if k != "all_running"}
        await RedisCache().set(
            f"{_PLAYLIST_MENU_PREFIX}{menu_id}",
            orjson.dumps(serializable),
            ex=_PLAYLIST_MENU_TTL,
            nx=False,
        )
    except Exception as err:
        logger.debug(f"缓存专辑选曲菜单失败: {err}")


async def _load_playlist_menu(context: ContextTypes.DEFAULT_TYPE, menu_id: str) -> dict | None:
    store: dict[str, dict] = context.bot_data.setdefault("playlist_menus", {})
    menu = store.get(menu_id)
    if menu is not None:
        return menu
    try:
        raw = await RedisCache().get(f"{_PLAYLIST_MENU_PREFIX}{menu_id}")
        if raw:
            loaded = orjson.loads(raw)
            if isinstance(loaded, dict) and loaded.get("entries"):
                loaded.setdefault("all_running", False)
                store[menu_id] = loaded
                return loaded
    except Exception as err:
        logger.debug(f"读取专辑选曲菜单失败: {err}")
    return None


def _build_playlist_menu_message(
    menu_id: str,
    menu: dict,
    page: int = 0,
    status_note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    entries: list[dict] = menu.get("entries") or []
    total = len(entries)
    total_pages = max(1, (total + _PLAYLIST_PAGE_SIZE - 1) // _PLAYLIST_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    title_html = html.escape(str(menu.get("title") or "专辑/合集"))
    author = str(menu.get("author") or "").strip()
    author_part = f"👤 {html.escape(author)} · " if author else ""
    lines = [
        f"💿 <b>{title_html}</b>",
        f"{author_part}共 {total} 首（第 {page + 1}/{total_pages} 页）",
        "",
    ]

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"📥 解析整张专辑 ({total} 首)", callback_data=f"pl:{menu_id}:all")]
    ]
    start = page * _PLAYLIST_PAGE_SIZE
    end = min(total, start + _PLAYLIST_PAGE_SIZE)
    for idx in range(start, end):
        item = entries[idx]
        track_title = str(item.get("title") or f"曲目 {idx + 1}")
        artist = str(item.get("artist") or "").strip()
        dur = int(item.get("duration") or 0)
        dur_str = f" ({dur // 60:02d}:{dur % 60:02d})" if dur > 0 else ""
        artist_str = f" — {artist}" if artist else ""
        lines.append(f"{idx + 1}. 🎵 {html.escape(track_title)}{html.escape(artist_str)}{dur_str}")

        btn_label = f"{idx + 1}. 🎵 {track_title}{artist_str}"
        if len(btn_label) > 38:
            btn_label = btn_label[:35] + "..."
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"pl:{menu_id}:item:{idx}")])

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ 上一页", callback_data=f"pl:{menu_id}:page:{page - 1}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"pl:{menu_id}:noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("下一页 ➡️", callback_data=f"pl:{menu_id}:page:{page + 1}"))
        rows.append(nav_row)

    lines.extend(["", "点击上方按钮选择单曲解析，或点击「解析整张专辑」："])
    if status_note:
        lines.extend(["", html.escape(status_note)])

    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _submit_parsed_upload(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    parsed_content: ParsedContent,
    source_urls: list[str],
    *,
    extra: dict | None = None,
    task_type: str = "parse",
    fetch_mode: str | None = None,
    show_status: bool = True,
) -> None:
    status_message = None
    if show_status:
        placeholder = "⏳ 正在处理原文件，请稍候..." if task_type == "fetch" else "⏳ 正在处理媒体，请稍候..."
        with contextlib.suppress(Exception):
            status_message = await _reply_plain(message, placeholder)
    task = TelegramUploadTask(
        user_id=user_id,
        context=message,
        message=message,
        status_message=status_message,
        parsed_content=parsed_content,
        media=[],
        mediathumb=None,
        urls=source_urls,
        task_type=task_type,
        fetch_mode=fetch_mode,
        extra=extra,
    )
    upload_queue_manager: TelegramUploadQueueManager = context.bot_data["upload_queue_manager"]
    await upload_queue_manager.submit(task)
    logger.info(f"已提交上传任务: {parsed_content.url} (用户: {user_id}, 类型: {task_type})")


async def _send_playlist_menu(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    parsed_content: ParsedContent,
    *,
    extra: dict | None = None,
    task_type: str = "parse",
    fetch_mode: str | None = None,
) -> None:
    menu_id = uuid4().hex[:12]
    user_id = message.from_user.id if message.from_user else message.chat.id
    menu = {
        "owner_id": user_id,
        "title": parsed_content.title or parsed_content.url,
        "author": parsed_content.author.name if parsed_content.author else "",
        "album_url": parsed_content.url,
        "extra": extra,
        "task_type": task_type,
        "fetch_mode": fetch_mode,
        "entries": [
            {
                "title": entry.title,
                "url": entry.url,
                "artist": entry.artist,
                "duration": entry.duration,
            }
            for entry in parsed_content.playlist_entries
        ],
        "created_at": time.time(),
        "all_running": False,
    }
    await _save_playlist_menu(context, menu_id, menu)
    text, markup = _build_playlist_menu_message(menu_id, menu, page=0)
    await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def _process_playlist_all(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    menu: dict,
    progress_msg: Message | None,
) -> None:
    registry: ProviderRegistry = context.bot_data["provider_registry"]
    telegram_channel = context.bot_data["telegram_channel"]
    upload_queue_manager: TelegramUploadQueueManager = context.bot_data["upload_queue_manager"]
    mc = telegram_channel.media_constraints
    entries: list[dict] = menu.get("entries") or []
    extra = menu.get("extra")
    task_type = str(menu.get("task_type") or "parse")
    fetch_mode = menu.get("fetch_mode")
    album_title = str(menu.get("title") or "专辑")

    submitted = 0
    failures: list[str] = []
    try:
        for idx, entry in enumerate(entries, start=1):
            track_title = str(entry.get("title") or f"曲目 {idx}")
            track_url = str(entry.get("url") or "")
            if not track_url:
                continue
            if progress_msg is not None:
                with contextlib.suppress(Exception):
                    await progress_msg.edit_text(
                        f"⏳ 正在解析整张专辑《{album_title}》 ({idx}/{len(entries)})：{track_title}",
                        parse_mode=None,
                    )

            parsed_list = await registry.parse([track_url], mc, extra=extra)
            if not parsed_list:
                failures.append(f"• {track_title}：未返回解析结果")
                continue
            item = parsed_list[0]
            if isinstance(item, Exception):
                failures.append(f"• {track_title}：{format_error_with_cookies_hint(item)}")
                continue
            if not item.media or not item.media.urls:
                failures.append(f"• {track_title}：未找到可下载的音频/媒体")
                continue

            waited = 0.0
            while len(upload_queue_manager.active_tasks.get(user_id, {})) >= upload_queue_manager.max_user_tasks:
                if waited >= 300.0:
                    failures.append(f"• {track_title}：等待队列空位超时")
                    break
                await asyncio.sleep(0.5)
                waited += 0.5
            else:
                await _submit_parsed_upload(
                    message,
                    context,
                    user_id,
                    item,
                    [track_url],
                    extra=extra,
                    task_type=task_type,
                    fetch_mode=fetch_mode,
                    show_status=False,
                )
                submitted += 1
    finally:
        menu["all_running"] = False

    summary_lines = [f"✅ 专辑《{album_title}》处理完成：共 {submitted}/{len(entries)} 首已加入上传队列。"]
    if failures:
        summary_lines.append("")
        summary_lines.append(f"以下 {len(failures)} 首无法解析：")
        summary_lines.extend(failures[:10])
        if len(failures) > 10:
            summary_lines.append(f"... 另有 {len(failures) - 10} 首失败")
    summary_text = "\n".join(summary_lines)[:3800]
    if progress_msg is not None:
        with contextlib.suppress(Exception):
            await progress_msg.edit_text(summary_text, parse_mode=None)


async def playlist_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button callbacks for album / playlist track selection."""
    query = update.callback_query
    if query is None:
        return
    msg = query.message
    if msg is None:
        await query.answer("消息上下文无效", show_alert=True)
        return

    parts = (query.data or "").split(":")
    if len(parts) < 3 or parts[0] != "pl":
        return

    menu_id = parts[1]
    action = parts[2]
    if action == "noop":
        await query.answer()
        return

    menu = await _load_playlist_menu(context, menu_id)
    if menu is None:
        await query.answer("该选曲菜单已过期，请重新发送专辑链接", show_alert=True)
        return

    entries: list[dict] = menu.get("entries") or []
    if action == "page":
        try:
            page = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            page = 0
        await query.answer()
        text, markup = _build_playlist_menu_message(menu_id, menu, page=page)
        with contextlib.suppress(BadRequest):
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    user_id = query.from_user.id if query.from_user else msg.chat.id
    if action == "item":
        try:
            idx = int(parts[3]) if len(parts) > 3 else -1
        except ValueError:
            idx = -1
        if idx < 0 or idx >= len(entries):
            await query.answer("无效的曲目索引", show_alert=True)
            return

        entry = entries[idx]
        track_url = str(entry.get("url") or "")
        track_title = str(entry.get("title") or f"曲目 {idx + 1}")
        await query.answer(f"正在解析：{track_title[:40]}")

        registry: ProviderRegistry = context.bot_data["provider_registry"]
        telegram_channel = context.bot_data["telegram_channel"]
        mc = telegram_channel.media_constraints
        extra = menu.get("extra")
        task_type = str(menu.get("task_type") or "parse")
        fetch_mode = menu.get("fetch_mode")

        parsed_list = await registry.parse([track_url], mc, extra=extra)
        if not parsed_list:
            await _reply_plain(msg, f"未能解析曲目：{track_title}")
            return
        item = parsed_list[0]
        if isinstance(item, Exception):
            logger.warning(f"专辑单曲解析错误: {item}")
            await _reply_plain(msg, format_error_with_cookies_hint(item))
            return
        if not item.media or not item.media.urls:
            caption = format_caption_for_telegram(item, mc)
            await msg.reply_text(caption)
            return
        await _submit_parsed_upload(
            msg,
            context,
            user_id,
            item,
            [track_url],
            extra=extra,
            task_type=task_type,
            fetch_mode=fetch_mode,
        )
        return

    if action == "all":
        if menu.get("all_running"):
            await query.answer("整张专辑已在后台解析队列中，请勿重复点击", show_alert=True)
            return
        menu["all_running"] = True
        album_title = str(menu.get("title") or "专辑")
        await query.answer(f"开始解析整张专辑（共 {len(entries)} 首）")
        progress_msg = None
        with contextlib.suppress(Exception):
            progress_msg = await _reply_plain(
                msg,
                f"⏳ 正在准备解析整张专辑《{album_title}》（共 {len(entries)} 首）...",
            )
        task = asyncio.create_task(_process_playlist_all(msg, context, user_id, menu, progress_msg))
        task_set: set[asyncio.Task] = context.bot_data.setdefault("playlist_tasks", set())
        task_set.add(task)
        task.add_done_callback(task_set.discard)
        return


async def parse(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle media URL parse requests."""
    raw_msg = update.message or update.channel_post
    raw_text = (raw_msg.text or raw_msg.caption or "") if raw_msg else ""
    cmd = _extract_command_name(raw_text)
    is_parse = cmd == "/parse"
    is_video = cmd == "/video"
    is_audio = cmd == "/audio"
    is_explicit = is_parse or is_video or is_audio
    is_private = bool(raw_msg and raw_msg.chat.type == ChatType.PRIVATE)

    message, urls = await message_to_urls(
        update,
        context,
        filter_group_auto=not is_explicit and not is_private,
        include_reply=is_explicit,
    )
    if message is None:
        return

    extra: dict | None = None
    if is_video:
        vid_text = message.text or message.caption or ""
        if not vid_text or len(texts := vid_text.split()) < 2:
            await message.reply_text("参数不正确，例如：/video 720P https://youtu.be/xxx 或 /video 720P BV1Y25Nz4EZ3")
            return
        extra = {"quality": texts[1]}
    elif is_audio:
        extra = {"media_type": "audio"}

    if not urls:
        if is_explicit or is_private:
            await message.reply_text("链接不正确或暂不支持该链接")
        return
    should_reply_on_limit = is_explicit or is_private
    if not await check_message_request_limit(message, reply_on_limit=should_reply_on_limit):
        return

    logger.info(f"Parse: {urls} (用户: {message.from_user.id if message.from_user else 'unknown'})")

    with contextlib.suppress(Exception):
        await message.reply_chat_action(ChatAction.TYPING)

    registry: ProviderRegistry = context.bot_data["provider_registry"]
    telegram_channel = context.bot_data["telegram_channel"]
    mc = telegram_channel.media_constraints

    parsed_results = await registry.parse(urls, mc, extra=extra)

    for f in parsed_results:
        if isinstance(f, Exception):
            logger.warning(f"解析错误: {f}")
            is_unsupported = isinstance(f, YtDlpException) and f.is_unsupported
            is_group = bool(message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP))
            is_login_required = requires_cookies_hint(str(f))
            if (
                is_explicit
                or (is_private and not is_unsupported)
                or (is_group and not is_unsupported and is_login_required)
            ):
                await _reply_plain(message, format_error_with_cookies_hint(f))
            elif is_private and is_unsupported:
                await _reply_plain(message, "未能从该链接提取到受支持的视频或音频内容")
            continue

        user_id = message.from_user.id if message.from_user else message.chat.id
        if not f.media and f.playlist_entries:
            await _send_playlist_menu(message, context, f, extra=extra, task_type="parse")
            continue

        if not f.media or not f.media.urls:
            caption = format_caption_for_telegram(f, mc)
            await message.reply_text(caption)
            continue

        await _submit_parsed_upload(message, context, user_id, f, urls, extra=extra, task_type="parse")


async def fetch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /file and /cover commands."""
    message, urls = await message_to_urls(update, context, filter_group_auto=False, include_reply=True)
    if message is None or not message.text:
        return
    if not urls:
        await message.reply_text("链接不正确")
        return
    if not await check_message_request_limit(message):
        return

    fetch_mode = "cover" if _extract_command_name(message.text) == "/cover" else "file"
    logger.info(f"Fetch ({fetch_mode}): {urls} (用户: {message.from_user.id if message.from_user else 'unknown'})")

    with contextlib.suppress(Exception):
        await message.reply_chat_action(ChatAction.TYPING)

    registry: ProviderRegistry = context.bot_data["provider_registry"]
    telegram_channel = context.bot_data["telegram_channel"]
    mc = telegram_channel.media_constraints

    parsed_results = await registry.parse(urls, mc)

    for f in parsed_results:
        if isinstance(f, Exception):
            logger.warning(f"解析错误: {f}")
            await _reply_plain(message, format_error_with_cookies_hint(f))
            continue

        user_id = message.from_user.id if message.from_user else message.chat.id
        if not f.media and f.playlist_entries:
            await _send_playlist_menu(message, context, f, task_type="fetch", fetch_mode=fetch_mode)
            continue

        if not f.media or not f.media.urls:
            continue

        await _submit_parsed_upload(
            message,
            context,
            user_id,
            f,
            urls,
            task_type="fetch",
            fetch_mode=fetch_mode,
        )


def _get_inline_upload_chat_id() -> int | str | None:
    raw = os.environ.get("INLINE_UPLOAD_CHAT_ID", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def _get_inline_parse_timeout() -> float:
    raw = os.environ.get("INLINE_PARSE_TIMEOUT", "").strip()
    if not raw:
        return 8.0
    try:
        return max(1.0, float(raw))
    except ValueError:
        return 8.0


def _get_pending_inline_store(context: ContextTypes.DEFAULT_TYPE) -> PendingInlineStore:
    store = context.bot_data.get("pending_inline_store")
    if not isinstance(store, PendingInlineStore):
        store = PendingInlineStore()
        context.bot_data["pending_inline_store"] = store
    return store


def _get_inline_active_tasks(context: ContextTypes.DEFAULT_TYPE) -> dict[str, tuple[int, str, str, float]]:
    active = context.bot_data.setdefault("inline_active_tasks", {})
    now = time.monotonic()
    stale = [k for k, v in active.items() if (now - v[3]) > 7200]
    for k in stale:
        active.pop(k, None)
    return active


async def inlineparse(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline queries with fast-path for cached/small clips and progressive fallback for heavy media."""
    inline_query = update.inline_query
    if inline_query is None:
        return None
    query = inline_query.query

    async def _help_results():
        return [
            InlineQueryResultArticle(
                id=uuid4().hex,
                title="Media Feed Bot 帮助",
                description="支持 Bilibili 及 yt-dlp 全平台视频/音频链接；在群组或私聊发送链接可自动下载上传。",
                reply_markup=SOURCE_CODE_MARKUP,
                input_message_content=InputTextMessageContent(await get_description(context)),
            )
        ]

    if not query:
        return await answer_inline_query(inline_query, await _help_results())
    inline_urls = _extract_urls_from_text(query, filter_group_auto=False)
    url = next(
        (u for u in inline_urls if is_bilibili_link(u) or _is_auto_media_url(u)), inline_urls[0] if inline_urls else ""
    )
    if not url:
        return await answer_inline_query(inline_query, await _help_results())
    logger.info(f"Inline: {url}")

    registry: ProviderRegistry = context.bot_data["provider_registry"]
    telegram_channel = context.bot_data["telegram_channel"]
    mc = telegram_channel.media_constraints
    pending_store = _get_pending_inline_store(context)
    user_id = inline_query.from_user.id if inline_query.from_user else 0

    try:
        parsed_list = await asyncio.wait_for(registry.parse([url], mc), timeout=_get_inline_parse_timeout())
    except asyncio.TimeoutError:
        logger.warning(f"Inline 解析超时，返回占位卡片后台继续处理: {url}")
        pending = pending_store.save(url=url, user_id=user_id, parsed_content=None)
        return await answer_inline_query(inline_query, [build_inline_placeholder_result(pending)])

    if not parsed_list:
        return await answer_inline_query(inline_query, await _help_results())

    f = parsed_list[0]
    if isinstance(f, Exception):
        logger.warning(f"解析错误! {f}")
        err_text = format_error_with_cookies_hint(f)[:1000]
        results = [
            InlineQueryResultArticle(
                id=uuid4().hex,
                title="解析错误！",
                description=err_text[:200],
                input_message_content=InputTextMessageContent(escape_markdown(err_text)),
            )
        ]
        return await answer_inline_query(inline_query, results)

    caption = format_caption_for_telegram(f, mc)

    if not f.media or not f.media.urls:
        results = [
            InlineQueryResultArticle(
                id=uuid4().hex,
                title=(f.author.name or f.title or f.url)[:200],
                description=(f.content or f.url)[:200],
                input_message_content=InputTextMessageContent(caption),
            )
        ]
        return await answer_inline_query(inline_query, results)

    if await should_use_progressive_inline(f):
        pending = pending_store.save(url=url, user_id=user_id, parsed_content=f, caption=caption)
        return await answer_inline_query(inline_query, [build_inline_placeholder_result(pending)])

    results, fallback = await build_media_inline_results(f, caption)
    if f.media.type in ("video", "audio") and not await has_cached_media(f):
        pending = pending_store.save(url=url, user_id=user_id, parsed_content=f, caption=caption)
        article_fallback = [build_inline_placeholder_result(pending)]
    else:
        article_fallback = build_article_fallback(f, caption)
    return await answer_inline_query(
        inline_query,
        results,
        fallback=fallback,
        article_fallback=article_fallback,
    )


async def chosen_inline_parse(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle ChosenInlineResult to download, show progress, and replace placeholder with media."""
    chosen = update.chosen_inline_result
    if chosen is None or not chosen.inline_message_id:
        return
    pending = _get_pending_inline_store(context).pop(chosen.result_id)
    if pending is None:
        return

    inline_message_id = chosen.inline_message_id
    user_id = chosen.from_user.id if chosen.from_user else pending.user_id
    registry: ProviderRegistry = context.bot_data["provider_registry"]
    telegram_channel = context.bot_data["telegram_channel"]
    upload_queue_manager: TelegramUploadQueueManager = context.bot_data["upload_queue_manager"]
    mc = telegram_channel.media_constraints
    progress_markup = build_inline_progress_markup(pending.token)

    f = pending.parsed_content
    if f is None:
        with contextlib.suppress(Exception):
            await context.bot.edit_message_text(
                text=html.escape("🔍 正在解析链接..."),
                inline_message_id=inline_message_id,
                parse_mode=ParseMode.HTML,
                reply_markup=progress_markup,
            )
        parsed_list = await registry.parse([pending.url], mc)
        if not parsed_list:
            with contextlib.suppress(Exception):
                await context.bot.edit_message_text(
                    text="无法解析该链接",
                    inline_message_id=inline_message_id,
                    parse_mode=None,
                    reply_markup=None,
                )
            return
        first = parsed_list[0]
        if isinstance(first, Exception):
            err_html = html.escape(format_error_with_cookies_hint(first)[:1000])
            with contextlib.suppress(Exception):
                await context.bot.edit_message_text(
                    text=err_html,
                    inline_message_id=inline_message_id,
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
            return
        f = first

    if not f.media or not f.media.urls:
        caption = format_caption_for_telegram(f, mc)
        with contextlib.suppress(Exception):
            await context.bot.edit_message_text(
                text=caption,
                inline_message_id=inline_message_id,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=None,
            )
        return

    task = TelegramUploadTask(
        user_id=user_id,
        context=None,
        bot=context.bot,
        inline_message_id=inline_message_id,
        inline_reply_markup=progress_markup,
        inline_upload_chat_id=_get_inline_upload_chat_id(),
        parsed_content=f,
        media=[],
        mediathumb=None,
        urls=[pending.url],
        task_type="parse",
    )
    _get_inline_active_tasks(context)[pending.token] = (user_id, task.task_id, inline_message_id, time.monotonic())
    await task.report_progress("⏳ 已加入下载队列，等待处理...", force=True)
    await upload_queue_manager.submit(task)


async def inline_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle cancel button presses on in-progress inline download messages."""
    query = update.callback_query
    if query is None or not query.data:
        return
    token = query.data.removeprefix(INLINE_CANCEL_CALLBACK_PREFIX)
    active_tasks = _get_inline_active_tasks(context)
    entry = active_tasks.get(token)
    if entry is None:
        await query.answer("任务已结束或已取消", show_alert=False)
        return
    owner_id, task_id, _inline_msg_id, _created_at = entry
    caller_id = query.from_user.id if query.from_user else 0
    admin_id = _get_admin_user_id()
    if caller_id != owner_id and (admin_id is None or caller_id != admin_id):
        await query.answer("仅发起人可取消", show_alert=True)
        return
    upload_queue_manager: TelegramUploadQueueManager = context.bot_data["upload_queue_manager"]
    cancelled = await upload_queue_manager.cancel_task(owner_id, task_id)
    active_tasks.pop(token, None)
    await query.answer("已取消下载" if cancelled else "任务已结束或已取消", show_alert=False)


def _collect_media_cache_keys(f: ParsedContent) -> list[str]:
    """Collect TelegramFileCache keys corresponding to a parsed item's video/audio/cover files."""
    if not f.media:
        return []
    raw_names: set[str] = {name for name in (f.media.filenames or []) if name}
    if f.media.filenames and f.media.merge_streams:
        merged = dash_merged_filename(f.media.filenames[0])
        if merged:
            raw_names.add(merged)
    if f.media.fallback_url:
        fallback_name = get_filename(f.media.fallback_url)
        if fallback_name:
            raw_names.add(fallback_name)
    if f.media.thumbnail_filename:
        raw_names.add(f.media.thumbnail_filename)

    keys: list[str] = []
    for name in raw_names:
        keys.append(name)
        keys.append(f"{DOCUMENT_CACHE_PREFIX}{name}")
    return keys


async def _clear_all_caches(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear parsed link video/audio caches without touching login state, rate limits, or active locks."""
    message = update.effective_message
    if message is None:
        return
    if not _is_admin(update):
        if _get_admin_user_id() is None and update.effective_user is not None:
            await _reply_plain(
                message,
                f"你的 Telegram 用户 ID 是：{update.effective_user.id}\n"
                "请将此 ID 配置到环境变量 ADMIN_USER_ID 后重启 Bot。",
            )
        elif message.chat.type == ChatType.PRIVATE:
            await _reply_plain(message, "仅管理员可执行 /clear all")
        return

    redis_deleted = await clear_all_cache()
    file_deleted = int(await TelegramFileCache.all().delete() or 0)

    temp_deleted = 0
    upload_queue_manager: TelegramUploadQueueManager | None = context.bot_data.get("upload_queue_manager")
    temp_skipped = bool(upload_queue_manager and any(upload_queue_manager.active_tasks.values()))
    if not temp_skipped and LOCAL_MEDIA_FILE_PATH.is_dir():
        for entry in LOCAL_MEDIA_FILE_PATH.iterdir():
            if entry.is_file() or entry.is_symlink():
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)
                    temp_deleted += 1

    temp_note = "（存在进行中任务，已跳过临时文件清理）" if temp_skipped else f"{temp_deleted} 个"
    logger.info(
        f"管理员 {update.effective_user.id if update.effective_user else 'unknown'} 执行 /clear all: "
        f"redis={redis_deleted}, file_cache={file_deleted}, temp={temp_deleted}"
    )
    await _reply_plain(
        message,
        f"✅ 已清空所有解析链接的视频/音频缓存（登录状态未受影响）：\n"
        f"• 链接解析缓存 (Redis)：{redis_deleted} 条\n"
        f"• 音视频文件缓存 (DB file_id)：{file_deleted} 条\n"
        f"• 临时媒体文件：{temp_note}\n"
        f"• Bilibili / YouTube 登录状态：已保留",
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear parsed link video/audio cache for given URLs, or all media caches for '/clear all' (admin only)."""
    if context.args and context.args[0].strip().lower() == "all":
        await _clear_all_caches(update, context)
        return
    message, urls = await message_to_urls(update, context, filter_group_auto=False, include_reply=True)
    if message is None:
        return
    if not urls:
        await message.reply_text("链接不正确")
        return
    logger.info(f"Clear: {urls}")

    registry: ProviderRegistry = context.bot_data["provider_registry"]
    telegram_channel = context.bot_data["telegram_channel"]
    mc = telegram_channel.media_constraints

    for f in await registry.parse(urls, mc):
        if isinstance(f, Exception):
            await _reply_plain(message, format_error_with_cookies_hint(f))
            continue
        for _key, value in f.cache_keys.items():
            if value:
                await RedisCache().delete(value)
        media_keys = _collect_media_cache_keys(f)
        if media_keys:
            await TelegramFileCache.filter(mediafilename__in=media_keys).delete()
        await message.reply_text(f"清除缓存成功：{escape_markdown(f.url)}\n请重新获取")


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel all queued tasks for the user."""
    message = update.effective_message
    if message is None:
        return

    user_id = message.from_user.id if message.from_user else message.chat.id
    upload_queue_manager: TelegramUploadQueueManager = context.bot_data["upload_queue_manager"]
    cancelled_count = await upload_queue_manager.cancel_user_tasks(user_id)

    if cancelled_count > 0:
        await message.reply_text(f"已取消 {cancelled_count} 个排队中的任务")
        logger.info(f"用户 {user_id} 通过 /cancel 命令取消了 {cancelled_count} 个任务")
    else:
        await message.reply_text("当前没有正在排队的任务")


async def tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show current tasks for the user."""
    message = update.effective_message
    if message is None:
        return

    user_id = message.from_user.id if message.from_user else message.chat.id
    upload_queue_manager: TelegramUploadQueueManager = context.bot_data["upload_queue_manager"]
    user_tasks = await upload_queue_manager.get_user_tasks(user_id)

    if user_tasks:
        await message.reply_text("当前正在进行的任务:\n" + "\n".join(escape_markdown(task) for task in user_tasks))
    else:
        await message.reply_text("当前没有正在进行的任务")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send welcome/help message."""
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(await get_description(context))


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception(context.error)


def add_handlers(application: Application) -> None:
    """Register all handlers on the application."""
    application.add_handler(CommandHandler("start", start, block=False))
    application.add_handler(CommandHandler("file", fetch, block=False))
    application.add_handler(CommandHandler("cover", fetch, block=False))
    application.add_handler(CommandHandler("cancel", cancel, block=False))
    application.add_handler(CommandHandler("tasks", tasks, block=False))
    application.add_handler(CommandHandler("clear", clear, block=False))
    application.add_handler(CommandHandler("video", parse, block=False))
    application.add_handler(CommandHandler("audio", parse, block=False))
    application.add_handler(CommandHandler("parse", parse, block=False))
    application.add_handler(CommandHandler("login", login, block=False))
    application.add_handler(CommandHandler("ytlogin", ytlogin, block=False))
    application.add_handler(CommandHandler("ytdlp", ytdlp_menu, block=False))
    application.add_handler(CallbackQueryHandler(ytdlp_callback, pattern=r"^ytdlp:", block=False))
    application.add_handler(CallbackQueryHandler(playlist_callback, pattern=r"^pl:", block=False))
    application.add_handler(
        MessageHandler(
            filters.Entity(MessageEntity.URL)
            | filters.Entity(MessageEntity.TEXT_LINK)
            | filters.CaptionEntity(MessageEntity.URL)
            | filters.CaptionEntity(MessageEntity.TEXT_LINK)
            | filters.Regex(BILIBILI_URL_REGEX)
            | filters.CaptionRegex(BILIBILI_URL_REGEX)
            | filters.Regex(GENERIC_URL_REGEX)
            | filters.CaptionRegex(GENERIC_URL_REGEX),
            parse,
            block=False,
        )
    )
    application.add_handler(
        CallbackQueryHandler(inline_cancel_callback, pattern=rf"^{INLINE_CANCEL_CALLBACK_PREFIX}", block=False)
    )
    application.add_handler(InlineQueryHandler(inlineparse, block=False))
    application.add_handler(ChosenInlineResultHandler(chosen_inline_parse, block=False))
    application.add_error_handler(error_handler)


def _get_token() -> str:
    token = os.environ.get("TOKEN") or os.environ.get("BOT_API_TOKEN")
    if token:
        return token
    if len(sys.argv) >= 2:
        return sys.argv[1]
    logger.error("Need TOKEN or BOT_API_TOKEN.")
    sys.exit(1)


def build_application(channel, provider_registry: ProviderRegistry, manage_db: bool = True) -> Application:
    """Build the Telegram bot application."""
    token = _get_token()
    local_mode = bool(os.environ.get("LOCAL_MODE", False))

    async def post_init(application: Application) -> None:
        if manage_db:
            await db_init()

        max_workers = int(os.environ.get("UPLOAD_WORKERS", 4))
        max_user_tasks = int(os.environ.get("MAX_USER_TASKS", 5))
        max_queue_size = int(os.environ.get("MAX_QUEUE_SIZE", 200))
        upload_queue_manager = TelegramUploadQueueManager(
            registry=provider_registry,
            constraints=channel.media_constraints,
            max_workers=max_workers,
            max_user_tasks=max_user_tasks,
            max_queue_size=max_queue_size,
        )
        await upload_queue_manager.start_workers()

        application.bot_data["upload_queue_manager"] = upload_queue_manager
        application.bot_data["provider_registry"] = provider_registry
        application.bot_data["telegram_channel"] = channel

        await channel.start(provider_registry)

        logger.info(f"上传队列管理器已启动 ({max_workers} 个 worker, 单用户任务上限: {max_user_tasks})")

        await application.bot.set_my_commands(
            [
                ["start", "关于 Media Feed Bot"],
                ["parse", "解析视频/音频/动态链接"],
                ["audio", "仅提取音频（支持 yt-dlp 全平台）"],
                ["video", "指定清晰度下载，如：/video 720P 链接"],
                ["file", "获取原始文件（不压缩）"],
                ["cover", "获取封面原图"],
                ["clear", "清除链接视频/音频缓存（管理员支持 /clear all）"],
                ["tasks", "查看当前任务"],
                ["cancel", "取消正在排队的任务"],
                ["login", "管理员扫码更新 Bilibili 登录凭证"],
                ["ytlogin", "管理员通过 yt.be/activate 授权登录 YouTube"],
                ["ytdlp", "管理员检查并持久化更新 yt-dlp"],
            ]
        )
        bot_me = await application.bot.get_me()
        logger.info(f"Media Feed Bot @{bot_me.username} started.")

    async def post_shutdown(application: Application) -> None:
        for task_key in ("bilibili_login_task", "youtube_login_task"):
            login_task: asyncio.Task | None = application.bot_data.get(task_key)
            if login_task and not login_task.done():
                login_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await login_task

        upload_queue_manager: TelegramUploadQueueManager | None = application.bot_data.get("upload_queue_manager")
        if upload_queue_manager:
            await upload_queue_manager.stop_workers()
            logger.info("上传队列管理器已停止")

        await channel.stop()
        if manage_db:
            await db_close()

    application = (
        Application.builder()
        .defaults(
            Defaults(
                parse_mode=ParseMode.MARKDOWN_V2,
                disable_notification=True,
                allow_sending_without_reply=True,
                block=False,
            )
        )
        .token(token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .media_write_timeout(1800)
        .read_timeout(60)
        .write_timeout(60)
        .base_url(os.environ.get("API_BASE_URL", "https://api.telegram.org/bot"))
        .base_file_url(os.environ.get("API_BASE_FILE_URL", "https://api.telegram.org/file/bot"))
        .local_mode(local_mode)
        .concurrent_updates(int(os.environ.get("SEMAPHORE_SIZE", 256)) if os.environ.get("SEMAPHORE_SIZE") else True)
        .rate_limiter(AIORateLimiter(max_retries=int(os.environ.get("API_MAX_RETRIES", 5))))
        .build()
    )

    add_handlers(application)
    return application


async def run_bot_async(channel, provider_registry: ProviderRegistry) -> None:
    """Run the Telegram bot inside an existing asyncio loop."""
    token = _get_token()
    application = build_application(channel, provider_registry, manage_db=False)

    await application.initialize()
    try:
        if application.post_init:
            await application.post_init(application)

        if os.environ.get("DOMAIN"):
            await application.updater.start_webhook(
                listen=os.environ.get("HOST", "0.0.0.0"),  # noqa: S104
                port=int(os.environ.get("PORT", 9000)),
                url_path=token,
                webhook_url=f"{os.environ.get('DOMAIN')}{token}",
                max_connections=100,
            )
        else:
            await application.updater.start_polling()

        await application.start()
        await asyncio.Event().wait()
    finally:
        if application.updater.running:
            await application.updater.stop()
        if application.running:
            await application.stop()
        await application.shutdown()
        if application.post_shutdown:
            await application.post_shutdown(application)


def run_bot(channel, provider_registry: ProviderRegistry) -> None:
    """Build and run the Telegram bot application."""
    token = _get_token()
    application = build_application(channel, provider_registry, manage_db=True)

    with db_context():
        if os.environ.get("DOMAIN"):
            application.run_webhook(
                listen=os.environ.get("HOST", "0.0.0.0"),  # noqa: S104
                port=int(os.environ.get("PORT", 9000)),
                url_path=token,
                webhook_url=f"{os.environ.get('DOMAIN')}{token}",
                max_connections=100,
            )
        else:
            application.run_polling()

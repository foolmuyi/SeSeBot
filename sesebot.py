import asyncio
import os
import io
import base64
import json
import re
import shutil
import time
import uuid
import logging
from collections import deque
from datetime import datetime
from threading import Event
from aichat import (
    ImageGenEditNotConfiguredError,
    run_image_genedit,
    parse_reminder_request,
    stream_ai_response,
)
from jandan import get_top_comments, get_comment_img, get_hot_sub_comments
from message_formatting import format_javdb_message, format_jandan_message, send_formatted_message
from javdb import (
    JavdbLoginRequiredError,
    JavdbPreviewUnavailableError,
    download_javdb_img,
    download_javdb_imgs,
    download_javdb_preview_video,
    get_javdb_movie_page,
    get_javdb_preview,
    get_javdb_ranking,
    get_javdb_reviews,
    refresh_javdb_session,
)
from shici import get_shici_card
from bnalpha import check_alpha
from youtube import CHANNEL_IDS, check_youtube
from sticker_gif import MAX_STICKER_BYTES, sticker_to_gif
from dotenv import load_dotenv
from PIL import Image
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.error import TimedOut, BadRequest, RetryAfter
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes, CallbackContext, CallbackQueryHandler
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)


class TelegramBot:
    FILTERED_MAXLEN = 400
    DEFAULT_REMINDER_TEXT = "到时间了，记得看看"
    MEDIA_GROUP_COLLECT_SECONDS = 1.2
    MAX_IMAGE_BYTES = 8 * 1024 * 1024

    def __init__(self, token):
        self.application = Application.builder().token(token).build()
        self.filtered = {}
        self.aichat_contexts = {}
        self.pending_media_groups = {}
        self.sticker_conversion_lock = asyncio.Semaphore(1)
        self.bot_id = None
        self.bot_username = None
        dir_path = os.path.dirname(os.path.abspath(__file__))
        whitelist_path = os.path.join(dir_path, "whitelist.json")
        with open(whitelist_path, "r") as f:
            self.whitelist = json.load(f)
        self.timezone_name = os.getenv("BOT_TIMEZONE", "Asia/Shanghai")
        try:
            self.timezone = ZoneInfo(self.timezone_name)
        except ZoneInfoNotFoundError:
            self.timezone_name = "Asia/Shanghai"
            self.timezone = ZoneInfo(self.timezone_name)
        self.reminder_store_path = os.path.join(dir_path, "reminders.json")
        self.reminders = self.load_reminders()

    def get_filtered_bucket(self, chat_id):
        filtered_bucket = self.filtered.get(chat_id)
        if isinstance(filtered_bucket, deque):
            return filtered_bucket
        if filtered_bucket is None:
            filtered_bucket = deque(maxlen=self.FILTERED_MAXLEN)
        else:
            filtered_bucket = deque(filtered_bucket, maxlen=self.FILTERED_MAXLEN)
        self.filtered[chat_id] = filtered_bucket
        return filtered_bucket

    @staticmethod
    def check_access(func):
        async def wrapper(self, update, context, *args, **kwargs):
            user_id = str(update.effective_user.id)
            if user_id not in self.whitelist:
                await update.message.reply_text("前面的区域以后再来探索吧:)")
                return
            return await func(self, update, context, *args, **kwargs)
        return wrapper

    def check_working_time(self):
        hour_seconds = 60*60
        day_seconds = 24*hour_seconds
        weekday = (time.time()//day_seconds + 3)%7    # 0~6
        hours = (time.time()//hour_seconds)%24    # 0~23 UTC
        if (weekday < 5) and (0 < hours < 9):
            return True
        else:
            return False

    def load_reminders(self):
        if not os.path.exists(self.reminder_store_path):
            return {}
        try:
            with open(self.reminder_store_path, "r", encoding="utf-8") as f:
                raw_data = json.load(f)
        except Exception:
            logger.exception("Failed to load reminder store: %s", self.reminder_store_path)
            return {}
        if isinstance(raw_data, list):
            reminder_items = raw_data
        elif isinstance(raw_data, dict):
            reminder_items = raw_data.values()
        else:
            return {}

        reminders = {}
        for item in reminder_items:
            if not isinstance(item, dict):
                continue
            reminder_id = str(item.get("id", "")).strip()
            chat_id = str(item.get("chat_id", "")).strip()
            if (not reminder_id) or (not chat_id):
                continue
            try:
                trigger_ts = float(item.get("trigger_ts", 0))
            except (TypeError, ValueError):
                continue
            if trigger_ts <= 0:
                continue
            reminders[reminder_id] = {
                "id": reminder_id,
                "chat_id": chat_id,
                "user_name": str(item.get("user_name", "")).strip(),
                "user_username": str(item.get("user_username", "")).strip(),
                "reminder_text": str(item.get("reminder_text", self.DEFAULT_REMINDER_TEXT)).strip() or self.DEFAULT_REMINDER_TEXT,
                "trigger_ts": trigger_ts,
            }
        return reminders

    def save_reminders(self):
        reminders_data = sorted(self.reminders.values(), key=lambda item: item.get("trigger_ts", 0))
        tmp_path = self.reminder_store_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(reminders_data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.reminder_store_path)
        except Exception:
            logger.exception("Failed to save reminder store: %s", self.reminder_store_path)

    def parse_remind_at(self, remind_at_text):
        text = (remind_at_text or "").strip()
        if not text:
            return None
        try:
            if ("T" in text) or text.endswith("Z") or ("+" in text[10:]) or ("-" in text[10:]):
                iso_text = text.replace("Z", "+00:00")
                dt_value = datetime.fromisoformat(iso_text)
                if dt_value.tzinfo is None:
                    return dt_value.replace(tzinfo=self.timezone)
                return dt_value.astimezone(self.timezone)
        except ValueError:
            pass
        for dt_format in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(text, dt_format).replace(tzinfo=self.timezone)
            except ValueError:
                continue
        return None

    def schedule_single_reminder(self, reminder):
        reminder_id = reminder["id"]
        job_name = f"user-reminder:{reminder_id}"
        for existing_job in self.application.job_queue.get_jobs_by_name(job_name):
            existing_job.schedule_removal()
        delay_seconds = max(1.0, float(reminder["trigger_ts"]) - time.time())
        logger.info("Reminder scheduled")
        self.application.job_queue.run_once(
            self.send_reminder,
            when=delay_seconds,
            chat_id=reminder["chat_id"],
            name=job_name,
            data={"id": reminder_id},
        )

    def restore_pending_reminders(self):
        if not self.reminders:
            return
        now_ts = time.time()
        stale_ids = []
        restored_count = 0
        for reminder_id, reminder in self.reminders.items():
            trigger_ts = float(reminder.get("trigger_ts", 0))
            if trigger_ts <= now_ts:
                stale_ids.append(reminder_id)
                continue
            self.schedule_single_reminder(reminder)
            restored_count += 1
        for reminder_id in stale_ids:
            self.reminders.pop(reminder_id, None)
        if stale_ids:
            self.save_reminders()
        if restored_count:
            logger.info("Restored %s reminder(s).", restored_count)

    async def send_reminder(self, context):
        if not context.job or not context.job.data:
            return
        reminder_id = str(context.job.data.get("id", "")).strip()
        if not reminder_id:
            return
        reminder = self.reminders.get(reminder_id)
        if not reminder:
            return
        if reminder.get("user_username"):
            target_user = f"@{reminder['user_username']}"
        else:
            target_user = reminder.get("user_name") or "你"
        reminder_msg = f"⏰ {target_user}，提醒时间到了：{reminder['reminder_text']}"
        try:
            await context.bot.send_message(chat_id=reminder["chat_id"], text=reminder_msg)
        except Exception:
            logger.exception("Failed to send reminder message: %s", reminder_id)
            self.application.job_queue.run_once(
                self.send_reminder,
                when=60,
                chat_id=reminder["chat_id"],
                name=f"user-reminder-retry:{reminder_id}",
                data={"id": reminder_id},
            )
            return
        logger.info("Reminder delivered")
        self.reminders.pop(reminder_id, None)
        self.save_reminders()

    @staticmethod
    def should_send_as_photo(media_bytes):
        try:
            with Image.open(io.BytesIO(media_bytes)) as image:
                img_width, img_height = image.size
        except Exception:
            return False
        if img_width <= 0 or img_height <= 0:
            return False
        return (
            (len(media_bytes) < 10 * 1024 * 1024)
            and ((img_width + img_height) < 10000)
            and (0.05 < (img_height / img_width) < 20)
        )

    async def send_image_media(self, chat_id, media_bytes, filename=None, as_animation=False):
        if as_animation:
            animation_kwargs = {}
            if filename:
                animation_kwargs["filename"] = filename
            await self.application.bot.send_animation(chat_id=chat_id, animation=media_bytes, **animation_kwargs)
            return

        if self.should_send_as_photo(media_bytes):
            await self.application.bot.send_photo(chat_id=chat_id, photo=media_bytes)
            return

        document_kwargs = {"chat_id": chat_id, "document": media_bytes}
        if filename:
            document_kwargs["filename"] = filename
        await self.application.bot.send_document(**document_kwargs)

    async def get_jandan_imgs(self, update, context):
        if update:
            logger.info("Jandan task started by command")
            chat_id = str(update.effective_message.chat.id)
            await update.effective_message.reply_text('你可少看点儿沙雕图吧！')
        else:
            if not self.check_working_time():
                return
            else:
                logger.info("Jandan task started by scheduler")
                chat_id = str(context.job.chat_id)
                await self.application.bot.send_message(chat_id=chat_id, text='沙雕图来咯')
        has_comment = False
        try:
            filtered_bucket = self.get_filtered_bucket(chat_id)
            comment = await asyncio.to_thread(get_top_comments, filtered_bucket)
            comment_id = comment['comment_id']
            has_comment = True
            filtered_bucket.append(comment_id)
            for img_url in comment['img_urls']:
                filename = img_url.split('/')[-1]
                img = await asyncio.to_thread(get_comment_img, img_url)
                is_gif = img_url.lower().endswith('.gif')
                await self.send_image_media(chat_id=chat_id, media_bytes=img, filename=filename, as_animation=is_gif)
        except TimedOut:  # Telegram自身Bug：发送成功后仍有可能收到TimeOut异常
            logger.warning("get_jandan_imgs got TimedOut after send", exc_info=True)
        except Exception as e:
            logger.exception("get_jandan_imgs failed")
            await self.application.bot.send_message(chat_id=chat_id, text=('Error:\n' + str(e)))
        finally:
            if has_comment == True:  # 至少要成功获取到图片链接才能尝试获取评论
                try:
                    hot_sub_comments = await asyncio.to_thread(get_hot_sub_comments, comment_id, structured=True)
                    message = format_jandan_message(hot_sub_comments, comment['comment_url'])
                    await send_formatted_message(self.application.bot.send_message, message, chat_id=chat_id)
                except Exception as e:
                    logger.exception("get_jandan_imgs hot_sub_comments failed")
                    await self.application.bot.send_message(chat_id=chat_id, text=('Error:\n' + str(e)))
        logger.info("Jandan task finished")

    async def get_shici_image(self, update=None, context=None):
        chat_id = None
        try:
            logger.info("Shici task started")
            if update:
                chat_id = str(update.effective_message.chat.id)
            elif context and context.job:
                chat_id = str(context.job.chat_id)
            else:
                raise ValueError("Missing chat context for shici task")
            filtered_bucket = self.get_filtered_bucket(chat_id)
            shici_card = await asyncio.to_thread(get_shici_card, filtered_bucket)
            filtered_bucket.append(shici_card["quote_id"])
            await self.send_image_media(
                chat_id=chat_id,
                media_bytes=shici_card["image_bytes"],
                filename=shici_card["filename"],
            )
            full_text = str(shici_card.get("full_text", "")).strip()
            full_text_url = str(shici_card.get("full_text_url", "")).strip()
            if not full_text_url:
                full_text_url = str(shici_card.get("source_url", "")).strip()

            if full_text_url:
                link_line = f"原文链接：{full_text_url}"
            else:
                link_line = ""

            if full_text:
                text_to_send = full_text
            else:
                text_to_send = "（原文为空）"

            if link_line:
                composed_text = f"{text_to_send}\n\n{link_line}"
            else:
                composed_text = text_to_send

            max_message_len = 4096
            if len(composed_text) > max_message_len:
                if not link_line:
                    composed_text = text_to_send[: max_message_len - 1].rstrip() + "…"
                else:
                    reserved = len("\n\n") + len(link_line)
                    available_text_len = max_message_len - reserved
                    if available_text_len <= 1:
                        composed_text = link_line[:max_message_len]
                    else:
                        truncated_text = text_to_send[: available_text_len - 1].rstrip() + "…"
                        composed_text = f"{truncated_text}\n\n{link_line}"

            await self.application.bot.send_message(chat_id=chat_id, text=composed_text)
            logger.info("Shici task finished")
        except Exception as e:
            logger.exception("get_shici_image failed")
            if update:
                await update.effective_message.reply_text("Error:\n" + str(e))
            elif chat_id:
                await self.application.bot.send_message(chat_id=chat_id, text="Error:\n" + str(e))

    async def get_javdb_cover(self, update):
        try:
            logger.info("JavDB cover task started")
            chat_id = str(update.effective_message.chat.id)
            filtered_bucket = self.get_filtered_bucket(chat_id)
            msg = await asyncio.to_thread(get_javdb_ranking, filtered_bucket)
            movie_cover_url = msg['img_src']
            movie_code = msg['code']
            notices = []
            try:
                movie_cover = await asyncio.to_thread(download_javdb_img, movie_cover_url)
                filename = movie_cover_url.split("/")[-1]
                await self.send_image_media(chat_id=chat_id, media_bytes=movie_cover, filename=filename)
            except Exception as exc:
                logger.warning("JavDB cover unavailable: %s", exc)
                notices.append('封面暂时无法获取。')
            try:
                movie_reviews = await asyncio.to_thread(get_javdb_reviews, msg['href'])
            except ValueError as exc:
                logger.warning("JavDB reviews unavailable: %s", exc)
                movie_reviews = []
                notice = str(exc) if isinstance(exc, JavdbLoginRequiredError) else '短评暂时无法获取，请稍后再试。'
                notices.append(notice)
            movie_info_msg = format_javdb_message(msg, movie_reviews, notices=notices)
            keyboard = [
                [InlineKeyboardButton("让我康康", callback_data=f"detail:{msg['href']}"), 
                 InlineKeyboardButton("换一个", callback_data='next:null')]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            await send_formatted_message(update.effective_message.reply_text, movie_info_msg, reply_markup=reply_markup)
            filtered_bucket.append(movie_code)
            logger.info("JavDB cover task finished")
        except Exception as e:
            logger.exception("get_javdb_cover failed")
            await update.effective_message.reply_text('Error:\n' + str(e))

    async def get_javdb_details(self, update, href):
        chat_id = str(update.effective_message.chat.id)
        try:
            logger.info("JavDB detail task started")
            await self.application.bot.send_message(chat_id=chat_id, text='我知道你很急，但你先别急...')
            page = await asyncio.to_thread(get_javdb_movie_page, href)
            video_cancel = Event()
            video_task = asyncio.create_task(asyncio.to_thread(
                download_javdb_preview_video, href, page=page, cancel_event=video_cancel,
            ))
            last_media_sent = None
            try:
                try:
                    image_urls = await asyncio.to_thread(get_javdb_preview, href, page=page)
                    last_media_sent = await self._send_javdb_preview_images(chat_id, image_urls)
                except Exception as exc:
                    logger.warning("JavDB preview images unavailable: %s", exc)
                    await self.application.bot.send_message(chat_id=chat_id, text='预览图暂时无法获取，请稍后再试。')
                    last_media_sent = time.monotonic()
                try:
                    preview_video = await video_task
                except Exception as exc:
                    logger.warning("JavDB preview video unavailable: %s", exc)
                    preview_video = None
                    preview_video_error = exc
                else:
                    preview_video_error = None
                if last_media_sent is not None:
                    delay = 1.5 - (time.monotonic() - last_media_sent)
                    if delay > 0:
                        await asyncio.sleep(delay)
                if preview_video:
                    await self.application.bot.send_video(
                        chat_id=chat_id,
                        video=preview_video,
                        filename=f"{href.rsplit('/', 1)[-1]}.mp4",
                        supports_streaming=True,
                    )
                elif preview_video_error is not None:
                    notice = str(preview_video_error) if isinstance(
                        preview_video_error, (JavdbLoginRequiredError, JavdbPreviewUnavailableError),
                    ) else '预告片暂时无法获取，请稍后再试。'
                    await self.application.bot.send_message(chat_id=chat_id, text=notice)
            finally:
                video_cancel.set()
                if not video_task.done():
                    video_task.cancel()
                await asyncio.gather(video_task, return_exceptions=True)
            logger.info("JavDB detail task finished")
        except Exception as e:
            logger.exception("get_javdb_details failed")
            try:
                await self.application.bot.send_message(chat_id=chat_id, text=('Error:\n' + str(e)))
            except Exception:
                logger.exception("Failed to send JavDB detail error notice")

    async def _send_javdb_preview_images(self, chat_id, image_urls):
        pending_photos = []
        last_media_sent = None
        valid_images = 0

        async def wait_for_media_slot():
            if last_media_sent is not None:
                delay = 1.5 - (time.monotonic() - last_media_sent)
                if delay > 0:
                    await asyncio.sleep(delay)

        async def flush_photos():
            nonlocal last_media_sent
            if not pending_photos:
                return
            await wait_for_media_slot()
            if len(pending_photos) == 1:
                await self.application.bot.send_photo(chat_id=chat_id, photo=pending_photos[0])
            else:
                await self.application.bot.send_media_group(
                    chat_id=chat_id,
                    media=[InputMediaPhoto(media=photo) for photo in pending_photos],
                )
            pending_photos.clear()
            last_media_sent = time.monotonic()

        for offset in range(0, len(image_urls), 10):
            batch_urls = image_urls[offset:offset + 10]
            preview_images = await asyncio.to_thread(download_javdb_imgs, batch_urls)
            for image_url, preview_image in zip(batch_urls, preview_images):
                if preview_image is None:
                    continue
                valid_images += 1
                if self.should_send_as_photo(preview_image):
                    pending_photos.append(preview_image)
                else:
                    # Documents cannot share a Telegram media group with photos.
                    await flush_photos()
                    await wait_for_media_slot()
                    filename = image_url.split("/")[-1]
                    await self.send_image_media(chat_id=chat_id, media_bytes=preview_image, filename=filename)
                    last_media_sent = time.monotonic()
            await flush_photos()
        if image_urls and not valid_images:
            raise ValueError('No valid JavDB preview images were downloaded')
        return last_media_sent

    async def get_alpha_news(self, context):
        try:
            if "last_news_ts" not in context.bot_data:
                context.bot_data['last_news_ts'] = time.time()
            alpha_news = await asyncio.to_thread(check_alpha, context.bot_data['last_news_ts'])
            context.bot_data['last_news_ts'] = alpha_news['ts']
        except Exception as e:
            logger.exception("get_alpha_news failed")
            return
        if alpha_news['msg']:
            chat_id = str(context.job.chat_id)
            await self.application.bot.send_message(chat_id=chat_id, text=alpha_news['msg'])
            logger.info("Alpha news delivered")
        else:
            logger.info("No alpha news found.")

    async def get_youtube_updates(self, context):
        seen_by_channel = context.bot_data.setdefault("youtube_seen_urls", {})
        for index, channel_id in enumerate(dict.fromkeys(CHANNEL_IDS)):
            if index:
                await asyncio.sleep(10)
            try:
                videos = await asyncio.to_thread(check_youtube, channel_id)
                if channel_id not in seen_by_channel:
                    seen_by_channel[channel_id] = {video["url"] for video in videos}
                    logger.info("YouTube channel initialized: %s", channel_id)
                    continue
                seen_urls = seen_by_channel[channel_id]
                for video in videos:
                    if video["url"] in seen_urls:
                        continue
                    await self.application.bot.send_message(
                        chat_id=context.job.chat_id,
                        text=video["msg"],
                        parse_mode=None,
                    )
                    seen_urls.add(video["url"])
                    logger.info("YouTube update delivered: %s", video["url"])
            except Exception:
                logger.exception("YouTube update check failed: %s", channel_id)

    @staticmethod
    def is_message_not_modified_error(exc):
        return "message is not modified" in str(exc).lower()

    async def edit_reply(self, reply_message, reply_text):
        try:
            await reply_message.edit_text(text=reply_text, parse_mode='Markdown')
            return
        except BadRequest as exc:
            if self.is_message_not_modified_error(exc):
                return
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.2)
            try:
                await reply_message.edit_text(text=reply_text, parse_mode='Markdown')
                return
            except BadRequest as retry_exc:
                if self.is_message_not_modified_error(retry_exc):
                    return
            except TimedOut:
                return
            except Exception:
                pass
        except TimedOut:
            return
        except Exception:
            pass

        try:
            await reply_message.edit_text(text=reply_text)
        except BadRequest as exc:
            if self.is_message_not_modified_error(exc):
                return
            logger.warning("edit_reply BadRequest", exc_info=True)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.2)
            try:
                await reply_message.edit_text(text=reply_text)
            except BadRequest as retry_exc:
                if self.is_message_not_modified_error(retry_exc):
                    return
                logger.warning("edit_reply retry BadRequest", exc_info=True)
            except TimedOut:
                return
            except Exception:
                logger.exception("edit_reply retry unexpected error")
        except TimedOut:
            return
        except Exception:
            logger.exception("edit_reply unexpected error")

    @staticmethod
    def _is_escaped(text, index):
        backslashes = 0
        i = index - 1
        while i >= 0 and text[i] == "\\":
            backslashes += 1
            i -= 1
        return (backslashes % 2) == 1

    def _scan_markdown_state(self, text):
        state = {
            "code_fence": False,
            "latex_block_dollar": False,
            "latex_block_bracket": False,
            "latex_inline_paren": False,
            "latex_inline_dollar": False,
        }
        i = 0
        n = len(text)
        while i < n:
            if text.startswith("```", i) and (not self._is_escaped(text, i)):
                state["code_fence"] = not state["code_fence"]
                i += 3
                continue

            if state["code_fence"]:
                i += 1
                continue

            if text.startswith("\\[", i) and (not self._is_escaped(text, i)):
                state["latex_block_bracket"] = True
                i += 2
                continue
            if text.startswith("\\]", i) and (not self._is_escaped(text, i)):
                state["latex_block_bracket"] = False
                i += 2
                continue
            if text.startswith("\\(", i) and (not self._is_escaped(text, i)):
                state["latex_inline_paren"] = True
                i += 2
                continue
            if text.startswith("\\)", i) and (not self._is_escaped(text, i)):
                state["latex_inline_paren"] = False
                i += 2
                continue
            if text.startswith("$$", i) and (not self._is_escaped(text, i)):
                state["latex_block_dollar"] = not state["latex_block_dollar"]
                i += 2
                continue
            if text[i] == "$" and (not self._is_escaped(text, i)):
                state["latex_inline_dollar"] = not state["latex_inline_dollar"]
                i += 1
                continue

            i += 1
        return state

    @staticmethod
    def _state_balanced(state):
        return not (
            state["code_fence"]
            or state["latex_block_dollar"]
            or state["latex_block_bracket"]
            or state["latex_inline_paren"]
            or state["latex_inline_dollar"]
        )

    @staticmethod
    def _boundary_markers_from_state(state):
        closing = []
        reopening = []
        if state["code_fence"]:
            closing.append("\n```")
            reopening.append("```\n")
        if state["latex_block_dollar"]:
            closing.append("\n$$")
            reopening.append("$$\n")
        if state["latex_block_bracket"]:
            closing.append("\\]")
            reopening.append("\\[")
        if state["latex_inline_paren"]:
            closing.append("\\)")
            reopening.append("\\(")
        if state["latex_inline_dollar"]:
            closing.append("$")
            reopening.append("$")
        return "".join(closing), "".join(reopening)

    def _close_unfinished_markdown(self, text, max_len=4096):
        base = text or ""
        state = self._scan_markdown_state(base)
        closing, _ = self._boundary_markers_from_state(state)
        if closing:
            allowed_len = max(0, max_len - len(closing))
            base = base[:allowed_len]
            return base + closing
        return base[:max_len]

    def split_message_for_markdown(self, message, limit=4096):
        if len(message) <= limit:
            return message, ""

        split_idx = limit
        min_limit = max(1, int(limit * 0.65))
        separators = set(["\n", " ", "\t", "。", "，", ",", ".", "!", "?", "；", ";", "：", ":"])
        for idx in range(limit, min_limit, -1):
            if message[idx - 1] not in separators:
                continue
            state = self._scan_markdown_state(message[:idx])
            if self._state_balanced(state):
                split_idx = idx
                break

        head_raw = message[:split_idx]
        tail_raw = message[split_idx:]

        state = self._scan_markdown_state(head_raw)
        closing, reopening = self._boundary_markers_from_state(state)

        allowed_head_len = max(1, limit - len(closing))
        head_core = head_raw[:allowed_head_len]
        head = head_core + closing
        carry_over = head_raw[allowed_head_len:]
        tail = reopening + carry_over + tail_raw
        return head, tail

    def build_streaming_text(self, text):
        cursor = "▌"
        clean_text = self._close_unfinished_markdown(text, max_len=4096-len(cursor))
        if not clean_text.strip():
            return cursor
        return clean_text + cursor

    async def keep_typing(self, chat_id, stop_event, interval=4.0):
        while not stop_event.is_set():
            try:
                await self.application.bot.send_chat_action(chat_id=chat_id, action="typing")
            except Exception:
                pass
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def ensure_aichat_context(self, chat_id):
        if (chat_id not in self.aichat_contexts.keys()) or (not self.aichat_contexts[chat_id]):
            self.aichat_contexts[chat_id] = [
                {
                    "role": "system",
                    "content": (
                        "默认使用简体中文，语言自然流畅，像真人一样，适当使用emoji。"
                        "不确定时要明确说明，不要编造事实。"
                        "当消息包含图片时，结合图片与文字一起回答。"
                        "尽量使用简单 Markdown，避免复杂或未闭合格式。"
                    ),
                }
            ]

    def estimate_message_size(self, content):
        if isinstance(content, str):
            return len(content)
        if isinstance(content, list):
            total_size = 0
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text":
                    total_size += len(item.get("text", ""))
                elif item.get("type") == "image_url":
                    total_size += 800
                else:
                    total_size += 200
            return total_size
        return len(str(content))

    def trim_aichat_context(self, chat_id, max_context_size=10000):
        est_tokens = sum([self.estimate_message_size(message['content']) for message in self.aichat_contexts[chat_id]])
        while (len(self.aichat_contexts[chat_id]) > 2) and (est_tokens > max_context_size):
            del self.aichat_contexts[chat_id][1]
            est_tokens = sum([self.estimate_message_size(message['content']) for message in self.aichat_contexts[chat_id]])

    async def _download_file_bytes(self, tg_file):
        if hasattr(tg_file, "download_as_bytearray"):
            file_bytes = await tg_file.download_as_bytearray()
            return bytes(file_bytes)
        if hasattr(tg_file, "download_to_memory"):
            buffer = io.BytesIO()
            await tg_file.download_to_memory(out=buffer)
            return buffer.getvalue()
        raise RuntimeError("当前 telegram 版本不支持图片下载接口")

    @staticmethod
    def _guess_image_mime_type(file_name):
        if not file_name:
            return None
        lowered = str(file_name).lower()
        if lowered.endswith((".jpg", ".jpeg")):
            return "image/jpeg"
        if lowered.endswith(".png"):
            return "image/png"
        if lowered.endswith(".webp"):
            return "image/webp"
        if lowered.endswith(".gif"):
            return "image/gif"
        if lowered.endswith(".bmp"):
            return "image/bmp"
        return None

    async def _extract_image_data_url(self, message):
        if not message:
            return None
        if message.photo:
            for photo_size in reversed(message.photo):
                tg_file = await photo_size.get_file()
                file_bytes = await self._download_file_bytes(tg_file)
                if len(file_bytes) > self.MAX_IMAGE_BYTES:
                    continue
                base64_data = base64.b64encode(file_bytes).decode("ascii")
                return f"data:image/jpeg;base64,{base64_data}"
            raise ValueError("图片太大，请压缩到 8MB 以内再试。")
        if not message.document:
            return None
        mime_type = (message.document.mime_type or "").strip().lower()
        if not mime_type.startswith("image/"):
            mime_type = self._guess_image_mime_type(message.document.file_name)
        if not mime_type:
            return None
        tg_file = await message.document.get_file()
        file_bytes = await self._download_file_bytes(tg_file)
        if len(file_bytes) > self.MAX_IMAGE_BYTES:
            raise ValueError("图片太大，请压缩到 8MB 以内再试。")
        base64_data = base64.b64encode(file_bytes).decode("ascii")
        return f"data:{mime_type};base64,{base64_data}"

    @staticmethod
    def _strip_bot_mention(text, bot_username):
        bot_username = str(bot_username or "").lstrip("@").strip()
        if not bot_username:
            return str(text or "").strip()
        pattern = rf"(?i)(?<!\w)@{re.escape(bot_username)}(?!\w)"
        return re.sub(pattern, "", str(text or "")).strip()

    async def build_user_multimodal_content(
        self,
        message,
        related_messages=None,
        bot_username=None,
        fallback_text=None,
    ):
        candidate_messages = []
        if message:
            candidate_messages.append(message)
        if related_messages:
            candidate_messages.extend(related_messages)

        message_text_parts = []
        image_data_urls = []
        seen_message_ids = set()
        seen_images = set()

        for candidate in candidate_messages:
            if not candidate:
                continue
            candidate_id = getattr(candidate, "message_id", None)
            if candidate_id is not None:
                if candidate_id in seen_message_ids:
                    continue
                seen_message_ids.add(candidate_id)
            candidate_text = self._strip_bot_mention(
                (candidate.text or candidate.caption or "").strip(),
                bot_username,
            )
            if candidate_text and candidate_text not in message_text_parts:
                message_text_parts.append(candidate_text)
            image_data_url = await self._extract_image_data_url(candidate)
            if image_data_url and image_data_url not in seen_images:
                seen_images.add(image_data_url)
                image_data_urls.append(image_data_url)

        message_text = "\n".join(message_text_parts).strip()
        # 用户回复图片消息但自己只发了文本时，自动附上关联图片
        if (not image_data_urls) and message and message.reply_to_message:
            replied_image = await self._extract_image_data_url(message.reply_to_message)
            if replied_image:
                image_data_urls.append(replied_image)

        if not message_text and fallback_text:
            message_text = fallback_text

        if not message_text and not image_data_urls:
            return None, None

        if image_data_urls:
            if message_text:
                prompt_text = message_text
            elif len(image_data_urls) > 1:
                prompt_text = f"请综合描述并分析这{len(image_data_urls)}张图片。"
            else:
                prompt_text = "请描述并分析这张图片。"
            content = [{"type": "text", "text": prompt_text}]
            for image_data_url in image_data_urls:
                content.append({"type": "image_url", "image_url": {"url": image_data_url}})
            if message_text:
                context_text = f"{message_text}\n[附带图片 {len(image_data_urls)} 张]"
            else:
                context_text = f"[用户发送了图片 {len(image_data_urls)} 张]"
            return content, context_text

        return message_text, message_text

    @staticmethod
    def _is_reply_to_bot(message, bot_id):
        if not message:
            return False
        replied_message = message.reply_to_message
        return bool(
            replied_message
            and replied_message.from_user
            and replied_message.from_user.id == bot_id
        )

    @staticmethod
    def _entity_text(text, entity):
        try:
            return entity.extract_from(text)
        except Exception:
            try:
                return text[entity.offset: entity.offset + entity.length]
            except Exception:
                return ""

    @staticmethod
    def _mentions_bot(message, bot_id, bot_username):
        if not message:
            return False
        bot_username = str(bot_username or "").lstrip("@").strip()
        text = (message.text or message.caption or "")
        if bot_username:
            pattern = rf"(?i)(?<!\w)@{re.escape(bot_username)}(?!\w)"
            if re.search(pattern, text):
                return True

        entities = list(message.entities or []) + list(message.caption_entities or [])
        for entity in entities:
            mentioned_user = getattr(entity, "user", None)
            if mentioned_user and getattr(mentioned_user, "id", None) == bot_id:
                return True
            if bot_username and "mention" in str(getattr(entity, "type", "")).lower():
                mention_text = TelegramBot._entity_text(text, entity).lower()
                if mention_text == f"@{bot_username.lower()}":
                    return True
        return False

    def _should_ai_reply_in_group(self, message, bot_id, bot_username):
        return self._is_reply_to_bot(message, bot_id) or self._mentions_bot(message, bot_id, bot_username)

    @staticmethod
    def _is_bot_message(message, bot_id):
        return bool(
            message
            and message.from_user
            and message.from_user.id == bot_id
        )

    @staticmethod
    def _message_text(message):
        if not message:
            return ""
        return (message.text or message.caption or "").strip()

    @staticmethod
    def _message_has_image_attachment(message):
        if not message:
            return False
        if message.photo:
            return True
        if message.document:
            mime_type = (message.document.mime_type or "").strip().lower()
            if mime_type.startswith("image/"):
                return True
            return TelegramBot._guess_image_mime_type(message.document.file_name) is not None
        return False

    def _build_replied_message_context(self, message, bot_id):
        replied_message = message.reply_to_message if message else None
        if not replied_message:
            return []

        role = "assistant" if self._is_bot_message(replied_message, bot_id) else "user"
        replied_text = self._message_text(replied_message)
        quote = getattr(message, "quote", None)
        quote_text = str(getattr(quote, "text", "") or "").strip()
        if quote_text and replied_text and quote_text in replied_text:
            replied_text = quote_text
        if self._message_has_image_attachment(replied_message):
            if replied_text:
                replied_text = f"{replied_text}\n[被回复消息包含图片]"
            else:
                replied_text = "[被回复消息包含图片]"
        if not replied_text:
            replied_text = "[被回复消息为非文本消息]"
        return [{"role": role, "content": replied_text}]

    def _append_aichat_context_once(self, chat_id, message):
        if not message:
            return
        for existing_message in self.aichat_contexts.get(chat_id, [])[-8:]:
            if (
                existing_message.get("role") == message.get("role")
                and existing_message.get("content") == message.get("content")
            ):
                return
        self.aichat_contexts[chat_id].append(message)

    @staticmethod
    def _pick_media_group_anchor(messages):
        if not messages:
            return None
        for message in messages:
            if (message.text or message.caption or "").strip():
                return message
        return messages[0]

    def _build_media_group_key(self, message):
        if not message or not message.media_group_id or not message.chat or not message.from_user:
            return None
        return f"{message.chat.id}:{message.from_user.id}:{message.media_group_id}"

    async def _queue_media_group_message(self, message, bot_id, bot_username=None):
        group_key = self._build_media_group_key(message)
        if not group_key:
            return
        bucket = self.pending_media_groups.get(group_key)
        if bucket is None:
            bucket = {"messages": [], "bot_id": bot_id, "bot_username": bot_username}
            self.pending_media_groups[group_key] = bucket
            bucket["task"] = asyncio.create_task(self._flush_media_group(group_key))
        bucket["messages"].append(message)

    async def _flush_media_group(self, group_key):
        await asyncio.sleep(self.MEDIA_GROUP_COLLECT_SECONDS)
        bucket = self.pending_media_groups.pop(group_key, None)
        if not bucket:
            return
        messages = list(bucket.get("messages") or [])
        if not messages:
            return
        messages.sort(key=lambda each: getattr(each, "message_id", 0))
        anchor_message = self._pick_media_group_anchor(messages)
        if not anchor_message:
            return
        chat_type = anchor_message.chat.type if anchor_message.chat else ""
        if chat_type != "private":
            bot_id = bucket.get("bot_id")
            bot_username = bucket.get("bot_username")
            if not any(self._should_ai_reply_in_group(each, bot_id, bot_username) for each in messages):
                return
        related_messages = [
            each for each in messages
            if each is not anchor_message
        ]
        try:
            replied_trigger_message = next(
                (each for each in messages if getattr(each, "reply_to_message", None)),
                anchor_message,
            )
            replied_message_context = self._build_replied_message_context(
                replied_trigger_message,
                bucket.get("bot_id"),
            )
            user_content, user_context_text = await self.build_user_multimodal_content(
                anchor_message,
                related_messages=related_messages,
                bot_username=bucket.get("bot_username"),
                fallback_text="请结合被回复的消息回答。" if replied_message_context else None,
            )
            if user_content is None:
                return
            await self._process_ai_chat(
                anchor_message,
                user_content,
                user_context_text,
                history_context_messages=replied_message_context,
            )
        except Exception as e:
            logger.exception("flush_media_group failed")
            try:
                await anchor_message.reply_text('Error:\n' + str(e))
            except Exception:
                pass

    async def _process_ai_chat(
        self,
        incoming_message,
        user_content,
        user_context_text,
        history_context_messages=None,
    ):
        typing_stop_event = None
        typing_task = None
        try:
            chat_id = str(incoming_message.chat.id)
            message_id = incoming_message.message_id
            typing_stop_event = asyncio.Event()
            typing_task = asyncio.create_task(self.keep_typing(chat_id, typing_stop_event))
            fast_reply = await self.application.bot.send_message(
                chat_id=chat_id,
                text="让我想想...",
                reply_to_message_id=message_id,
            )

            self.ensure_aichat_context(chat_id)
            self.trim_aichat_context(chat_id)
            for context_message in history_context_messages or []:
                self._append_aichat_context_once(chat_id, context_message)
            llm_messages = self.aichat_contexts[chat_id] + [{"role": "user", "content": user_content}]
            self.aichat_contexts[chat_id].append({"role": "user", "content": user_context_text})

            logger.info("Waiting for LLM response...")
            full_text = ''    # 整个回答完整文本
            current_message = ''    # 最新一条消息
            buffer_text = ''    # 单次消息更新
            async for chunk in stream_ai_response(llm_messages):
                full_text += chunk
                current_message += chunk
                buffer_text += chunk
                if len(current_message) > 4096:
                    finished_message, current_message = self.split_message_for_markdown(current_message, limit=4096)
                    await self.edit_reply(fast_reply, finished_message)
                    await asyncio.sleep(1.5)  # MAX_MESSAGES_PER_SECOND_PER_CHAT = 1
                    if len(current_message.strip()) > 0:
                        new_message = current_message
                    else:
                        new_message = ''
                    fast_reply = await self.application.bot.send_message(chat_id=chat_id,
                        text=self.build_streaming_text(new_message), reply_to_message_id=message_id)
                    await asyncio.sleep(1.5)
                    buffer_text = ''
                    continue
                if len(buffer_text) > 100:
                    await self.edit_reply(fast_reply, self.build_streaming_text(current_message))
                    buffer_text = ''
                    await asyncio.sleep(3.5)  # MAX_MESSAGES_PER_MINUTE_PER_GROUP = 20
            reply_text = current_message if current_message.strip() else "（空回复）"
            if reply_text != "（空回复）":
                reply_text = self._close_unfinished_markdown(reply_text, max_len=4096)
            await self.edit_reply(fast_reply, reply_text[:4096])
            self.aichat_contexts[chat_id].append({"role": "assistant", "content": full_text})
            self.trim_aichat_context(chat_id)
            logger.info("Reply sent successfully")
        finally:
            if typing_stop_event:
                typing_stop_event.set()
            if typing_task:
                try:
                    await typing_task
                except Exception:
                    pass

    @check_access
    async def start_command(self, update, context):
        logger.info("Command /start triggered")
        chat_id = str(update.message.chat.id)
        if (chat_id not in self.filtered.keys()) and (chat_id not in self.aichat_contexts.keys()):
            await update.message.reply_text("欢迎使用")
        else:
            await update.message.reply_text("历史记录已清除,仿佛身体被掏空")
        self.filtered[chat_id] = deque(maxlen=self.FILTERED_MAXLEN)
        self.aichat_contexts[chat_id] = []

    @check_access
    async def javdb_command(self, update, context):
        logger.info("Command /javdb triggered")
        try:
            await self.get_javdb_cover(update)
        except Exception as e:
            logger.exception("javdb_command failed")
            await update.effective_message.reply_text('Error:\n' + str(e))

    @check_access
    async def jandan_command(self, update, context):
        logger.info("Command /jandan triggered")
        try:
            await self.get_jandan_imgs(update, context)
        except Exception as e:
            logger.exception("jandan_command failed")
            await update.effective_message.reply_text('Error:\n' + str(e))

    @check_access
    async def shici_command(self, update, context):
        logger.info("Command /shici triggered")
        try:
            await self.get_shici_image(update)
        except Exception as e:
            logger.exception("shici_command failed")
            await update.effective_message.reply_text("Error:\n" + str(e))

    @check_access
    async def draw_command(self, update, context):
        logger.info("Command /draw triggered")
        incoming_message = update.effective_message
        prompt = " ".join(context.args).strip()
        if not prompt:
            await incoming_message.reply_text(
                "用法：/draw <提示词>\n"
                "示例1：/draw 傍晚海边的赛博朋克城市，电影感构图\n"
                "示例2：回复一张图片并发送 /draw 改成水彩插画风格"
            )
            return

        status_reply = None
        try:
            status_reply = await incoming_message.reply_text("正在生成/编辑图片，请稍候...")
        except Exception:
            pass

        async def finish_status(text):
            if status_reply:
                await self.edit_reply(status_reply, text)
            else:
                await incoming_message.reply_text(text)

        input_image_urls = []
        seen_images = set()
        for candidate_message in (incoming_message, incoming_message.reply_to_message):
            try:
                image_data_url = await self._extract_image_data_url(candidate_message)
            except ValueError as exc:
                await finish_status(f"参考图无效：{exc}")
                return
            if image_data_url and image_data_url not in seen_images:
                seen_images.add(image_data_url)
                input_image_urls.append(image_data_url)

        try:
            result = await asyncio.to_thread(
                run_image_genedit,
                prompt,
                input_image_urls,
            )
            await self.send_image_media(
                chat_id=str(incoming_message.chat.id),
                media_bytes=result["image_bytes"],
                filename=result.get("filename"),
            )
            revised_prompt = str(result.get("revised_prompt", "")).strip()
            input_count = int(result.get("input_image_count", 0) or 0)
            if input_count > 0:
                message_lines = [f"已完成图片生成/编辑（模型：{result.get('model', 'unknown')}，参考图：{input_count}张）"]
            else:
                message_lines = [f"已完成图片生成/编辑（模型：{result.get('model', 'unknown')}）"]
            if revised_prompt and revised_prompt != prompt:
                if len(revised_prompt) > 240:
                    revised_prompt = revised_prompt[:239].rstrip() + "…"
                message_lines.append(f"模型优化提示词：{revised_prompt}")
            await finish_status("\n".join(message_lines))
        except ImageGenEditNotConfiguredError as exc:
            await finish_status(
                "图片生成/编辑功能当前不可用。\n"
                f"{exc}\n"
                "请联系管理员检查模型与鉴权配置后重试。"
            )
        except ValueError as exc:
            await finish_status(f"请求无效：{exc}")
        except Exception as exc:
            logger.exception("draw_command failed")
            error_text = str(exc).strip()
            if error_text:
                if len(error_text) > 300:
                    error_text = error_text[:299].rstrip() + "…"
                if input_image_urls:
                    await finish_status(f"图片生成/编辑失败：{error_text}\n当前模型可能不支持参考图输入，请改用纯文本生成或更换模型。")
                else:
                    await finish_status(f"图片生成/编辑失败：{error_text}")
            else:
                if input_image_urls:
                    await finish_status("图片生成/编辑失败：请检查模型可用性和 API 权限。当前模型可能不支持参考图输入。")
                else:
                    await finish_status("图片生成/编辑失败：请检查模型可用性和 API 权限。")

    @check_access
    async def remind_command(self, update, context):
        logger.info("Command /remind triggered")
        status_reply = None
        try:
            status_reply = await update.effective_message.reply_text("正在设置提醒，请稍候...")
        except Exception:
            pass

        async def finish_status(text):
            if status_reply:
                await self.edit_reply(status_reply, text)
            else:
                await update.effective_message.reply_text(text)

        remind_input = " ".join(context.args).strip()
        if not remind_input:
            await finish_status(
                "用法：/remind <自然语言提醒>\n例如：/remind 明天早上8点提醒我开会"
            )
            return
        try:
            now_dt = datetime.now(self.timezone)
            now_text = now_dt.strftime("%Y-%m-%d %H:%M")
            parsed = await asyncio.to_thread(
                parse_reminder_request,
                remind_input,
                now_text,
                self.timezone_name,
            )
            if not parsed.get("is_reminder"):
                await finish_status("没有识别到提醒意图，请用“几点几分提醒我做什么”的格式。")
                return
            if parsed.get("error"):
                await finish_status(f"提醒解析失败：{parsed['error']}")
                return
            remind_at_text = parsed.get("remind_at", "")
            target_dt = self.parse_remind_at(remind_at_text)
            if target_dt is None:
                await finish_status(f"时间格式无法识别：{remind_at_text}")
                return
            if target_dt <= now_dt:
                await finish_status(
                    f"提醒时间需要晚于当前时间（当前 {now_text} {self.timezone_name}）。"
                )
                return
            reminder_text = parsed.get("reminder_text", "").strip() or self.DEFAULT_REMINDER_TEXT
            reminder_id = uuid.uuid4().hex[:12]
            user = update.effective_message.from_user
            reminder = {
                "id": reminder_id,
                "chat_id": str(update.effective_message.chat.id),
                "user_name": user.full_name or "",
                "user_username": user.username or "",
                "reminder_text": reminder_text,
                "trigger_ts": target_dt.timestamp(),
            }
            self.reminders[reminder_id] = reminder
            self.save_reminders()
            self.schedule_single_reminder(reminder)
            logger.info("Reminder created")
            await finish_status(
                f"提醒已设置：{target_dt.strftime('%Y-%m-%d %H:%M')}（{self.timezone_name}）\n内容：{reminder_text}"
            )
        except Exception as e:
            logger.exception("remind_command failed")
            await finish_status('Error:\n' + str(e))

    async def ping_command(self, update, context):
        logger.info("Command /ping triggered")
        user_id = str(update.effective_message.from_user.id)
        chat_id = str(update.effective_message.chat.id)
        await update.message.reply_text(f"Pong! 你的userid是{user_id}，当前chatid是{chat_id}")

    async def javdb_button(self, update, context):
        query = update.callback_query
        await query.answer()
        data = query.data.split(':')
        action = data[0]
        param = data[1]
        if action == "next":
            await self.get_javdb_cover(update)
        elif action == "detail":
            await self.get_javdb_details(update, param)

    @staticmethod
    def _safe_bot_attr(bot, attr_name):
        try:
            return getattr(bot, attr_name, None)
        except Exception:
            return None

    async def _get_bot_identity(self, context):
        bot_id = self.bot_id or self._safe_bot_attr(context.bot, "id")
        bot_username = self.bot_username or self._safe_bot_attr(context.bot, "username")
        if bot_id and bot_username:
            return bot_id, bot_username

        bot_user = await context.bot.get_me()
        self.bot_id = getattr(bot_user, "id", None) or bot_id
        self.bot_username = getattr(bot_user, "username", None) or bot_username
        return self.bot_id, self.bot_username

    async def handle_sticker(self, update, context):
        message = update.effective_message
        if not message or not message.sticker or message.chat.type != "private":
            return
        if not message.from_user or str(message.from_user.id) not in self.whitelist:
            return
        sticker = message.sticker
        sticker_format = "tgs" if sticker.is_animated else "webm" if sticker.is_video else "webp"
        status_reply = None
        try:
            if sticker.file_size and sticker.file_size > MAX_STICKER_BYTES:
                await message.reply_text("贴纸文件太大，请发送 8MB 以内的贴纸。")
                return
            try:
                status_reply = await message.reply_text("正在将贴纸转换为 GIF，请稍候...")
            except Exception:
                logger.warning("Failed to send sticker conversion status", exc_info=True)
            async with self.sticker_conversion_lock:
                await context.bot.send_chat_action(chat_id=message.chat.id, action="upload_document")
                tg_file = await sticker.get_file()
                sticker_bytes = await self._download_file_bytes(tg_file)
                gif_bytes = await sticker_to_gif(sticker_bytes, sticker_format)
            # Return the actual GIF file; send_animation can transcode it to MP4.
            await message.reply_document(
                document=gif_bytes, filename="sticker.gif", disable_content_type_detection=True,
            )
        except Exception as exc:
            logger.exception("Sticker to GIF conversion failed")
            error_text = f"贴纸转 GIF 失败：{exc}"
            if status_reply:
                try:
                    await status_reply.edit_text(error_text)
                    return
                except Exception:
                    logger.warning("Failed to update sticker conversion status", exc_info=True)
            await message.reply_text(error_text)
        else:
            if status_reply:
                try:
                    await status_reply.delete()
                except Exception:
                    logger.warning("Failed to delete sticker conversion status", exc_info=True)
                    try:
                        await status_reply.edit_text("转换完成，GIF 已发送。")
                    except Exception:
                        logger.warning("Failed to update sticker conversion status", exc_info=True)

    async def handle_message(self, update, context):
        incoming_message = update.effective_message
        if not incoming_message or not incoming_message.from_user:
            return
        user_id = str(incoming_message.from_user.id)
        if user_id not in self.whitelist:
            return
        try:
            bot_id, bot_username = await self._get_bot_identity(context)
            if incoming_message.media_group_id:
                await self._queue_media_group_message(
                    incoming_message,
                    bot_id,
                    bot_username=bot_username,
                )
                return
            chat_type = incoming_message.chat.type if incoming_message.chat else ""
            is_private_chat = chat_type == "private"
            if not is_private_chat:
                if not self._should_ai_reply_in_group(incoming_message, bot_id, bot_username):
                    return

            replied_message_context = self._build_replied_message_context(incoming_message, bot_id)
            user_content, user_context_text = await self.build_user_multimodal_content(
                incoming_message,
                bot_username=bot_username,
                fallback_text="请结合被回复的消息回答。" if replied_message_context else None,
            )
            if user_content is None:
                return

            await self._process_ai_chat(
                incoming_message,
                user_content,
                user_context_text,
                history_context_messages=replied_message_context,
            )
        except Exception as e:
            logger.exception("handle_message failed")
            await update.effective_message.reply_text('Error:\n' + str(e))

    def add_handlers(self):
        self.application.add_handler(CommandHandler('start', self.start_command))
        self.application.add_handler(CommandHandler('javdb', self.javdb_command))
        self.application.add_handler(CommandHandler('jandan', self.jandan_command))
        self.application.add_handler(CommandHandler('shici', self.shici_command))
        self.application.add_handler(CommandHandler('draw', self.draw_command))
        self.application.add_handler(CommandHandler('remind', self.remind_command))
        self.application.add_handler(CommandHandler('ping', self.ping_command))
        self.application.add_handler(CallbackQueryHandler(self.javdb_button))
        self.application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.Sticker.ALL, self.handle_sticker))
        ai_chat_filters = (filters.TEXT | filters.PHOTO | filters.Document.ALL) & (~filters.COMMAND)
        self.application.add_handler(MessageHandler(ai_chat_filters, self.handle_message))

    async def job_wrapper(self, context):
        await self.get_shici_image(update=None, context=context)

    async def refresh_javdb_login(self, context):
        try:
            await asyncio.to_thread(refresh_javdb_session)
        except ValueError as exc:
            logger.warning('JavDB session keepalive failed: %s', exc)

    def set_scheduler(self):
        GROUP_CHAT_ID = os.getenv('GROUP_CHAT_ID')
        logger.info("Scheduler initialized")
        self.application.job_queue.run_repeating(
            self.job_wrapper,
            interval=65536,
            chat_id=GROUP_CHAT_ID,
            name='scheduled shici',
            job_kwargs={"jitter": 16384},
        )
        self.application.job_queue.run_repeating(self.get_alpha_news, interval=300, chat_id=GROUP_CHAT_ID, name='scheduled news')
        if CHANNEL_IDS:
            self.application.job_queue.run_repeating(
                self.get_youtube_updates,
                interval=3600,
                first=1,
                chat_id=GROUP_CHAT_ID,
                name='scheduled youtube',
            )
        if os.getenv('JAVDB_COOKIE', '').strip():
            self.application.job_queue.run_repeating(
                self.refresh_javdb_login,
                interval=3600,
                first=60,
                name='scheduled javdb login',
            )
        self.restore_pending_reminders()

    def run(self):
        ffmpeg_path = shutil.which('ffmpeg')
        if ffmpeg_path:
            logger.info("FFmpeg found: %s", ffmpeg_path)
        else:
            logger.warning(
                "FFmpeg was not found in PATH. JavDB preview videos and WebM sticker-to-GIF "
                "conversion require FFmpeg. Run bash install.sh on Ubuntu/Debian, "
                "or install it with sudo apt install ffmpeg. "
                "Continuing bot startup."
            )
        gifsicle_path = shutil.which('gifsicle')
        if gifsicle_path:
            logger.info("gifsicle found: %s", gifsicle_path)
        else:
            logger.warning(
                "gifsicle was not found in PATH. Additional lossless GIF optimization is disabled. "
                "Run bash install.sh on Ubuntu/Debian, or install it with sudo apt install gifsicle. "
                "Continuing bot startup."
            )
        self.add_handlers()
        self.set_scheduler()
        logger.info("Bot is running...")
        self.application.run_polling()

if __name__ == '__main__':
    load_dotenv()
    log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    logging.basicConfig(
        level=logging.ERROR,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    project_dir = os.path.dirname(os.path.abspath(__file__))
    project_loggers = {"__main__"}
    for filename in os.listdir(project_dir):
        if filename.endswith(".py") and filename != "__init__.py":
            project_loggers.add(filename[:-3])
    for logger_name in project_loggers:
        logging.getLogger(logger_name).setLevel(log_level)
    token = os.getenv('BOT_TOKEN')
    bot = TelegramBot(token)
    bot.run()

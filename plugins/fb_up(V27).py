import os
import time
import json
import asyncio
import aiohttp

from urllib.parse import quote

from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait
from pyrogram.enums import ParseMode

from config import Config


# =========================================================
# CONFIGURATION
# =========================================================

GRAPH_URL = "https://graph.facebook.com/v27.0"
CHUNK_SIZE = 8 * 1024 * 1024
FB_SETTINGS_FILE = "fb_settings.json"
TG_MESSAGE_LIMIT = 3900


# =========================================================
# SETTINGS DATABASE
# =========================================================

def load_fb_settings():
    try:
        if os.path.exists(FB_SETTINGS_FILE):
            with open(FB_SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception as e:
        print(f"FB settings database error: {e}")
    return {}


def save_fb_settings(data):
    temp_file = FB_SETTINGS_FILE + ".tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(temp_file, FB_SETTINGS_FILE)


def get_fb_settings(user_id):
    data = load_fb_settings()
    user_settings = data.get(str(user_id), {})
    return {
        "token": user_settings.get("token") or Config.FB_PAGE_TOKEN,
        "page_id": user_settings.get("page_id") or Config.FB_PAGE_ID,
        "custom_token": bool(user_settings.get("token")),
        "custom_page": bool(user_settings.get("page_id"))
    }


def set_fb_token(user_id, token):
    data = load_fb_settings()
    user_settings = data.setdefault(str(user_id), {})
    user_settings["token"] = token
    save_fb_settings(data)


def set_fb_page(user_id, page_id):
    data = load_fb_settings()
    user_settings = data.setdefault(str(user_id), {})
    user_settings["page_id"] = page_id
    save_fb_settings(data)


def reset_fb_settings(user_id):
    data = load_fb_settings()
    data.pop(str(user_id), None)
    save_fb_settings(data)


# =========================================================
# SAFE MESSAGE EDIT
# =========================================================

async def safe_edit(msg: Message, text: str):
    try:
        await msg.edit_text(
            text,
            parse_mode=ParseMode.DISABLED,
            disable_web_page_preview=True
        )
    except FloodWait as e:
        await asyncio.sleep(e.value)
        try:
            await msg.edit_text(
                text,
                parse_mode=ParseMode.DISABLED,
                disable_web_page_preview=True
            )
        except Exception:
            pass
    except Exception:
        pass


# =========================================================
# FACEBOOK RESPONSE HANDLER
# =========================================================

async def facebook_json(response):
    try:
        result = await response.json(content_type=None)
    except Exception:
        body = await response.text()
        raise Exception(f"Facebook returned invalid response: {body[:1000]}")

    if response.status >= 400 or "error" in result:
        error = result.get("error", {})
        message = error.get("message", str(result))
        code = error.get("code", "Unknown")
        subcode = error.get("error_subcode")
        raise Exception(
            f"Facebook API Error [{code}"
            f"{' / ' + str(subcode) if subcode else ''}]: {message}"
        )

    return result


# =========================================================
# PROGRESS UPDATE
# =========================================================

async def progress_update(uploaded, total, msg, start_data, label="⬆️ Uploading"):
    now = time.time()

    if now - start_data["last"] >= 4:
        percent = uploaded * 100 / total if total else 0
        speed = uploaded / (now - start_data["start"] + 1)
        eta = (total - uploaded) / speed if speed > 0 else 0

        await safe_edit(
            msg,
            f"{label}\n\n"
            f"{percent:.2f}% completed\n"
            f"📦 {uploaded / 1024 / 1024:.2f} / {total / 1024 / 1024:.2f} MB\n"
            f"⚡ Speed: {speed / 1024 / 1024:.2f} MB/s\n"
            f"⏳ ETA: {int(eta)}s"
        )

        start_data["last"] = now


# =========================================================
# FETCH VIDEO INFORMATION
# =========================================================

async def get_video_info(session, video_id, token):
    fields = ",".join([
        "id",
        "permalink_url",
        "title",
        "description",
        "created_time",
        "updated_time",
        "length",
        "is_published",
        "picture",
        "embed_html"
    ])

    async with session.get(
        f"{GRAPH_URL}/{video_id}",
        params={
            "access_token": token,
            "fields": fields
        }
    ) as response:
        return await facebook_json(response)


# =========================================================
# FACEBOOK UPLOAD CORE
# =========================================================

async def upload_to_facebook(
    file_path,
    title,
    desc,
    published,
    msg,
    token,
    page_id,
    unlisted=False
):
    size = os.path.getsize(file_path)
    time_data = {"start": time.time(), "last": time.time()}
    timeout = aiohttp.ClientTimeout(total=None)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        endpoint = f"{GRAPH_URL}/{page_id}/videos"

        # START UPLOAD

        async with session.post(
            endpoint,
            params={
                "access_token": token,
                "upload_phase": "start",
                "file_size": size
            }
        ) as response:
            start_res = await facebook_json(response)

        session_id = start_res.get("upload_session_id")

        if not session_id:
            raise Exception(
                f"Facebook did not return upload_session_id: {start_res}"
            )

        start_offset = int(start_res.get("start_offset", 0))
        end_offset = int(start_res.get("end_offset", 0))

        # TRANSFER VIDEO CHUNKS

        with open(file_path, "rb") as f:
            while start_offset < size:
                f.seek(start_offset)

                read_size = min(
                    CHUNK_SIZE,
                    end_offset - start_offset
                    if end_offset > start_offset
                    else CHUNK_SIZE
                )

                chunk = f.read(read_size)

                if not chunk:
                    raise Exception("Unable to read next video chunk.")

                data = aiohttp.FormData()
                data.add_field(
                    "video_file_chunk",
                    chunk,
                    filename="video.mp4",
                    content_type="application/octet-stream"
                )

                async with session.post(
                    endpoint,
                    params={
                        "access_token": token,
                        "upload_phase": "transfer",
                        "upload_session_id": session_id,
                        "start_offset": start_offset
                    },
                    data=data
                ) as response:
                    transfer_res = await facebook_json(response)

                new_offset = int(
                    transfer_res.get("start_offset", start_offset)
                )

                new_end_offset = int(
                    transfer_res.get("end_offset", new_offset)
                )

                if new_offset <= start_offset:
                    raise Exception("Facebook upload offset did not advance.")

                start_offset = new_offset
                end_offset = new_end_offset

                await progress_update(
                    start_offset,
                    size,
                    msg,
                    time_data
                )

        # FINISH UPLOAD

        await safe_edit(
            msg,
            "✅ Video transferred successfully!\n\n"
            "⏳ Finalizing Facebook video..."
        )

        finish_params = {
            "access_token": token,
            "upload_phase": "finish",
            "upload_session_id": session_id,
            "title": title,
            "description": desc,
            "published": str(published).lower(),
            "secret": str(unlisted).lower()
        }

        async with session.post(
            endpoint,
            params=finish_params
        ) as response:
            finish_res = await facebook_json(response)

        # GET VIDEO ID

        video_id = (
            finish_res.get("video_id")
            or finish_res.get("id")
            or start_res.get("video_id")
            or start_res.get("id")
        )

        if not video_id:
            raise Exception(
                f"Facebook did not return a video ID: {finish_res}"
            )

        finish_res["video_id"] = str(video_id)

        # FETCH ALL AVAILABLE VIDEO INFORMATION

        await safe_edit(
            msg,
            "✅ Upload completed!\n\n"
            "🔍 Retrieving Facebook video information..."
        )

        try:
            video_info = await get_video_info(
                session,
                video_id,
                token
            )
            finish_res.update(video_info)
        except Exception as e:
            finish_res["metadata_error"] = str(e)

        return finish_res


# =========================================================
# FORMAT VIDEO DURATION
# =========================================================

def format_duration(seconds):
    if seconds is None:
        return "Unavailable"

    try:
        seconds = int(float(seconds))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)

        if hours:
            return f"{hours:02}:{minutes:02}:{seconds:02}"

        return f"{minutes:02}:{seconds:02}"
    except Exception:
        return str(seconds)


# =========================================================
# FORMAT FINAL MESSAGE
# =========================================================

def format_video_result(res, title, desc, page_id, published, unlisted):
    video_id = str(res.get("video_id", res.get("id", "Unknown")))

    # OFFICIAL PERMALINK

    permalink = res.get("permalink_url")

    if permalink:
        video_url = (
            permalink if permalink.startswith("http")
            else f"https://www.facebook.com{permalink}"
        )
    else:
        video_url = f"https://www.facebook.com/{video_id}"

    # SHARE URL

    share_url = (
        "https://www.facebook.com/sharer/sharer.php?u="
        + quote(video_url, safe="")
    )

    # VISIBILITY

    if unlisted:
        visibility = "Unlisted"
    elif published:
        visibility = "Published"
    else:
        visibility = "Unpublished / Draft"

    # PUBLISHED STATUS

    actual_published = res.get("is_published")

    if actual_published is None:
        published_status = "Not returned"
    else:
        published_status = "Yes" if actual_published else "No"

    # THUMBNAIL

    thumbnail = res.get("picture") or "Unavailable"

    # EMBED HTML

    embed_html = res.get("embed_html")

    if embed_html:
        embed_html = embed_html.replace("\n", " ").strip()
    else:
        embed_html = "Unavailable"

    # DATES

    created = res.get("created_time", "Unavailable")
    updated = res.get("updated_time", "Unavailable")

    # DESCRIPTION

    description = res.get("description") or desc or "None"

    # DURATION

    duration = format_duration(res.get("length"))

    # BUILD MESSAGE

    lines = [
        "✅ FACEBOOK UPLOAD COMPLETE",
        "",
        f"📌 Title: {title or res.get('title') or 'Untitled'}",
        f"📝 Description: {description}",
        "",
        "🎬 VIDEO INFORMATION",
        f"🆔 Video ID: {video_id}",
        f"📄 Page ID: {page_id}",
        f"⏱ Duration: {duration}",
        f"🔓 Visibility: {visibility}",
        f"🌍 Published: {published_status}",
        "",
        "🔗 VIDEO LINKS",
        f"▶️ Watch: {video_url}",
        f"📤 Share: {share_url}",
        "",
        "🖼 THUMBNAIL",
        thumbnail,
        "",
        "📅 VIDEO DATES",
        f"Created: {created}",
        f"Updated: {updated}",
        "",
        "💻 EMBED HTML",
        embed_html
    ]

    if res.get("metadata_error"):
        lines.extend([
            "",
            "⚠️ Metadata retrieval warning:",
            res["metadata_error"]
        ])

    text = "\n".join(lines)

    # TELEGRAM MESSAGE LIMIT

    if len(text) > TG_MESSAGE_LIMIT:
        text = text[:TG_MESSAGE_LIMIT - 30] + "\n\n... Message shortened."

    return text


# =========================================================
# COMMON FACEBOOK HANDLER
# =========================================================

async def fb_handler(client, message, published, unlisted=False):
    if not message.from_user:
        return

    if not message.reply_to_message or not message.reply_to_message.video:
        return await message.reply("❗ Reply to a video with this command.")

    user_id = message.from_user.id
    settings = get_fb_settings(user_id)

    token = settings["token"]
    page_id = settings["page_id"]

    if not token or not page_id:
        return await message.reply(
            "❌ Facebook configuration missing!\n\n"
            "Set your Facebook token and Page ID first:\n\n"
            "/fb_settoken YOUR_ACCESS_TOKEN\n"
            "/fb_setpage YOUR_PAGE_ID"
        )

    parts = message.text.split(" ", 2)

    title = parts[1] if len(parts) > 1 else "Uploaded via Bot"
    desc = parts[2] if len(parts) > 2 else ""

    status = await message.reply("⬇️ Downloading video...")

    start_data = {
        "start": time.time(),
        "last": time.time()
    }

    file_path = None

    try:
        # DOWNLOAD VIDEO

        file_path = await message.reply_to_message.download(
            progress=lambda c, t: client.loop.create_task(
                progress_update(
                    c,
                    t,
                    status,
                    start_data,
                    "⬇️ Downloading"
                )
            )
        )

        if not file_path:
            raise Exception("Telegram download failed.")

    except Exception as e:
        await safe_edit(
            status,
            f"❌ Download failed:\n{str(e)}"
        )
        return

    await safe_edit(
        status,
        "✅ Download complete!\n\n"
        "⬆️ Uploading to Facebook..."
    )

    try:
        # FACEBOOK UPLOAD

        res = await upload_to_facebook(
            file_path=file_path,
            title=title,
            desc=desc,
            published=published,
            msg=status,
            token=token,
            page_id=page_id,
            unlisted=unlisted
        )

        # FINAL RESULT

        final_message = format_video_result(
            res=res,
            title=title,
            desc=desc,
            page_id=page_id,
            published=published,
            unlisted=unlisted
        )

        await safe_edit(status, final_message)

    except Exception as e:
        await safe_edit(
            status,
            f"❌ FACEBOOK UPLOAD FAILED!\n\n{str(e)[:3000]}"
        )

    finally:
        # CLEANUP

        if file_path:
            try:
                os.remove(file_path)
            except Exception:
                pass


# =========================================================
# SET FACEBOOK TOKEN
# =========================================================

@Client.on_message(filters.command("fb_settoken"))
async def fb_settoken(client, message):
    if not message.from_user:
        return

    parts = message.text.split(maxsplit=1)

    if len(parts) < 2:
        return await message.reply(
            "❗ Usage:\n/fb_settoken YOUR_ACCESS_TOKEN"
        )

    token = parts[1].strip()

    set_fb_token(message.from_user.id, token)

    await message.reply(
        "✅ Facebook Access Token Updated!\n\n"
        "Your custom token has been saved."
    )


# =========================================================
# SET FACEBOOK PAGE ID
# =========================================================

@Client.on_message(filters.command("fb_setpage"))
async def fb_setpage(client, message):
    if not message.from_user:
        return

    parts = message.text.split(maxsplit=1)

    if len(parts) < 2:
        return await message.reply(
            "❗ Usage:\n/fb_setpage YOUR_PAGE_ID"
        )

    page_id = parts[1].strip()

    set_fb_page(message.from_user.id, page_id)

    await message.reply(
        "✅ Facebook Page ID Updated!\n\n"
        f"🆔 Page ID: {page_id}"
    )


# =========================================================
# FACEBOOK SETTINGS
# =========================================================

@Client.on_message(filters.command("fb_settings"))
async def fb_settings(client, message):
    if not message.from_user:
        return

    settings = get_fb_settings(message.from_user.id)

    token = settings["token"]
    page_id = settings["page_id"]

    if token:
        token_display = (
            token[:8] + "..." + token[-5:]
            if len(token) > 15 else "Configured"
        )
    else:
        token_display = "❌ Not configured"

    page_display = page_id or "❌ Not configured"

    await message.reply(
        "⚙️ Facebook Settings\n\n"
        f"🔑 Token: {token_display}\n"
        f"🆔 Page ID: {page_display}\n\n"
        f"🔑 Custom token: {'✅' if settings['custom_token'] else '❌ Default'}\n"
        f"🆔 Custom Page ID: {'✅' if settings['custom_page'] else '❌ Default'}"
    )


# =========================================================
# RESET FACEBOOK SETTINGS
# =========================================================

@Client.on_message(filters.command("fb_reset"))
async def fb_reset(client, message):
    if not message.from_user:
        return

    reset_fb_settings(message.from_user.id)

    await message.reply(
        "♻️ Facebook settings reset!\n\n"
        "Your custom Token and Page ID have been removed.\n"
        "The bot will now use the default values from Config."
    )


# =========================================================
# PUBLIC UPLOAD
# =========================================================

@Client.on_message(filters.command("fb_public") & filters.reply)
async def fb_public(client, message):
    await fb_handler(
        client,
        message,
        published=True,
        unlisted=False
    )


# =========================================================
# UNLISTED UPLOAD
# =========================================================

@Client.on_message(filters.command("fb_unlisted") & filters.reply)
async def fb_unlisted(client, message):
    await fb_handler(
        client,
        message,
        published=True,
        unlisted=True
    )


# =========================================================
# UNPUBLISHED / DRAFT UPLOAD
# =========================================================

@Client.on_message(filters.command("fb_draft") & filters.reply)
async def fb_draft(client, message):
    await fb_handler(
        client,
        message,
        published=False,
        unlisted=False
)

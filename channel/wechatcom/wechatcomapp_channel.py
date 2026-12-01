# -*- coding=utf-8 -*-
import io
import os
import time
import uuid
import zipfile
from urllib.parse import urlparse

import web
from wechatpy.enterprise import parse_message
from wechatpy.enterprise.crypto import WeChatCrypto
from wechatpy.enterprise.exceptions import InvalidCorpIdException
from wechatpy.exceptions import InvalidSignatureException, WeChatClientException

from bridge.context import Context
from bridge.reply import Reply, ReplyType
from channel.chat_channel import ChatChannel
from channel.wechatcom.wechatcomapp_client import WechatComAppClient
from channel.wechatcom.wechatcomapp_message import WechatComAppMessage
from common.i18n import t as _t
from common.log import logger
from common.media_download import MAX_FILE_BYTES, MAX_IMAGE_BYTES, download_bytes, download_to_file, remove_download
from common.singleton import singleton
from common import state_dir
from common.utils import compress_imgfile, fsize, split_string_by_utf8_length, convert_webp_to_png, remove_markdown_symbol
from config import conf
from voice.audio_convert import any_to_amr, split_audio

MAX_UTF8_LEN = 2048

# Total wall-clock budgets for remote downloads; the socket timeout alone does
# not stop a server that keeps trickling bytes.
_MAX_REMOTE_IMAGE_SECONDS = 60
_MAX_REMOTE_FILE_SECONDS = 300

# 企业微信「上传临时素材」的硬性大小上限，超限即返回 40006 invalid file size。
# 这不是本地限制，调大没有用，只能在发送前把文件压到上限以内。
_WECOM_MEDIA_LIMITS = {
    "image": 10 * 1024 * 1024,
    "voice": 2 * 1024 * 1024,
    "video": 10 * 1024 * 1024,
    "file": 20 * 1024 * 1024,
}

# 这些格式本身已压缩，再打一次 zip 基本压不动，直接判定超限，省掉几十秒白等。
_PRECOMPRESSED_EXTS = {
    ".zip", ".rar", ".7z", ".gz", ".bz2", ".xz", ".tar",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".bmp",
    ".mp4", ".mov", ".avi", ".mkv", ".flv", ".wmv",
    ".mp3", ".m4a", ".aac", ".wav", ".amr", ".flac",
    ".docx", ".xlsx", ".pptx", ".pdf",
}


def _human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return "{:.0f}B".format(num) if unit == "B" else "{:.1f}{}".format(num, unit)
        num /= 1024.0


def _zip_for_wecom(path: str) -> str:
    """把超限文件压成 zip 放到 tmp 目录，返回 zip 路径。"""
    zip_path = _media_tmp_path("wechatcom_zip", ".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(path, arcname=os.path.basename(path))
    return zip_path



@singleton
class WechatComAppChannel(ChatChannel):
    NOT_SUPPORT_REPLYTYPE = []
    channel_type = "wechatcom_app"  # 定义渠道类型

    def __init__(self):
        super().__init__()
        self.corp_id = conf().get("wechatcom_corp_id")
        self.secret = conf().get("wechatcomapp_secret")
        self.agent_id = conf().get("wechatcomapp_agent_id")
        self.token = conf().get("wechatcomapp_token")
        self.aes_key = conf().get("wechatcomapp_aes_key")
        self._http_server = None
        logger.info(
            "[wechatcom] Initializing WeCom app channel, corp_id: {}, agent_id: {}".format(self.corp_id, self.agent_id)
        )
        # Fail fast with a readable message when the channel is enabled but its
        # required credentials are missing. Otherwise WeChatCrypto concatenates
        # a None aes_key with a string and raises an opaque
        # "unsupported operand type(s) for +: 'NoneType' and 'str'".
        missing = [
            key
            for key, val in (
                ("wechatcom_corp_id", self.corp_id),
                ("wechatcomapp_token", self.token),
                ("wechatcomapp_aes_key", self.aes_key),
            )
            if not val
        ]
        if missing:
            raise RuntimeError(
                "[wechatcom] WeCom app channel is enabled but missing required config: "
                + ", ".join(missing)
                + ". Fill them in config.json or remove 'wechatcom_app' from channel_type."
            )
        self.crypto = WeChatCrypto(self.token, self.aes_key, self.corp_id)
        self.client = WechatComAppClient(self.corp_id, self.secret)

    def startup(self):
        # start message listener
        # 1. 创建 /wxcomapp/ 的 web.py 应用
        wecom_urls = ("/wxcomapp/?", "channel.wechatcom.wechatcomapp_channel.Query")
        wecom_app = web.application(wecom_urls, globals(), autoreload=False)
        wecom_wsgi = wecom_app.wsgifunc()

        # 2. 获取 WebChannel 的 WSGI 函数（等待就绪，最多 3 秒）
        from channel.web.web_channel import WebChannel as _WebChannel
        web_ch = _WebChannel()
        wsgi_func = None
        for _ in range(30):
            if hasattr(web_ch, '_wsgi_func') and web_ch._wsgi_func:
                wsgi_func = web_ch._wsgi_func
                break
            time.sleep(0.1)

        if wsgi_func is None:
            logger.error("[wechatcom] WebChannel not ready, /auth/wecom/* will not work")
            wsgi_func = wecom_wsgi  # fallback: standalone /wxcomapp/ only

        # 3. 合并：/wxcomapp/ 归自己，其余全部交给 WebChannel
        def combined_wsgi(environ, start_response):
            path = environ.get('PATH_INFO', '')
            if path.startswith('/wxcomapp'):
                return wecom_wsgi(environ, start_response)
            return wsgi_func(environ, start_response)

        port = conf().get("wechatcomapp_port", 9898)
        logger.info("[wechatcom] ✅ WeCom app channel started successfully")
        logger.info("[wechatcom] 📡 Listening on http://0.0.0.0:{}/wxcomapp/".format(port))
        logger.info("[wechatcom] 📡 Non-/wxcomapp/ paths proxied to WebChannel (OAuth/chat/api)")

        func = web.httpserver.StaticMiddleware(combined_wsgi)
        func = web.httpserver.LogMiddleware(func)
        server = web.httpserver.WSGIServer(("0.0.0.0", port), func)
        self._http_server = server
        try:
            server.start()
        except (KeyboardInterrupt, SystemExit):
            server.stop()

    def stop(self):
        if self._http_server:
            try:
                self._http_server.stop()
                logger.info("[wechatcom] HTTP server stopped")
            except Exception as e:
                logger.warning(f"[wechatcom] Error stopping HTTP server: {e}")
            self._http_server = None
        # The client owns a token-refresh thread; a channel that is replaced by
        # a restart must not leave it polling for a client nobody uses.
        try:
            self.client.close()
        except Exception as e:
            logger.warning(f"[wechatcom] Error stopping the token refresher: {e}")

    def send(self, reply: Reply, context: Context):
        receiver = context["receiver"]
        if reply.type in [ReplyType.TEXT, ReplyType.ERROR, ReplyType.INFO]:
            reply_text = remove_markdown_symbol(reply.content)
            texts = split_string_by_utf8_length(reply_text, MAX_UTF8_LEN)
            if len(texts) > 1:
                logger.info("[wechatcom] text too long, split into {} parts".format(len(texts)))
            # `ChatChannel._send` retries a raising `send()` from the first part,
            # so a rejected middle part must not escape: that repeats every part
            # that already reached the user. wechatpy raises on a non-zero
            # errcode, which is exactly what used to bubble out of here.
            # A partial failure is only logged; only a total failure raises,
            # where nothing went out and the retry cannot duplicate anything.
            # weixin_channel._send_text documents the same rule.
            rejected = 0
            reason = ""
            for i, text in enumerate(texts):
                try:
                    self.client.message.send_text(self.agent_id, receiver, text)
                except Exception as e:
                    rejected += 1
                    reason = str(e)
                    logger.error(
                        "[wechatcom] failed to send text part {}/{}: {}".format(i + 1, len(texts), e))
                if i != len(texts) - 1:
                    time.sleep(0.5)  # 休眠0.5秒，防止发送过快乱序
            if rejected == len(texts):
                raise RuntimeError(
                    "[wechatcom] all {} text part(s) rejected for {}: {}".format(
                        len(texts), receiver, reason))
            if rejected:
                logger.error(
                    "[wechatcom] {}/{} text part(s) rejected for {}: {}".format(
                        rejected, len(texts), receiver, reason))
            logger.info("[wechatcom] Do send text to {}: {}".format(receiver, reply_text))
        elif reply.type == ReplyType.VOICE:
            owned = []
            try:
                media_ids = []
                file_path = reply.content
                amr_file = os.path.splitext(file_path)[0] + ".amr"
                owned += [file_path, amr_file]
                any_to_amr(file_path, amr_file)
                duration, files = split_audio(amr_file, 60 * 1000)
                if len(files) > 1:
                    logger.info("[wechatcom] voice too long {}s > 60s , split into {} parts".format(duration / 1000.0, len(files)))
                owned += files
                for path in files:
                    # 上传后必须关闭句柄：Windows 上仍被占用的文件无法删除，
                    # 会让下面的临时文件清理静默失败（reply*.amr 残留）。
                    with open(path, "rb") as voice_file:
                        response = self.client.media.upload("voice", voice_file)
                    logger.debug("[wechatcom] upload voice response: {}".format(response))
                    media_ids.append(response["media_id"])
            except ImportError as e:
                logger.error("[wechatcom] voice conversion failed: {}".format(e))
                logger.error("[wechatcom] please install pydub: pip install pydub")
                return
            except WeChatClientException as e:
                logger.error("[wechatcom] upload voice failed: {}".format(e))
                return
            finally:
                for path in owned:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            for media_id in media_ids:
                self.client.message.send_voice(self.agent_id, receiver, media_id)
                time.sleep(1)
            logger.info("[wechatcom] sendVoice={}, receiver={}".format(reply.content, receiver))
        elif reply.type == ReplyType.IMAGE_URL:  # 本地文件或从网络下载图片
            img_url = reply.content
            local_path = img_url[7:] if img_url.startswith("file://") else img_url
            if os.path.isfile(local_path):
                # An image the agent generated itself arrives as a local path, so
                # reading it is the only way it can ever reach the user; the file
                # branch below already resolves "file://" this way.
                with open(local_path, "rb") as image_file:
                    image_storage = io.BytesIO(image_file.read())
            else:
                try:
                    image_storage = io.BytesIO(download_bytes(
                        img_url, MAX_IMAGE_BYTES, timeout=60, max_seconds=_MAX_REMOTE_IMAGE_SECONDS,
                    ))
                except Exception as e:
                    # The exception text can carry the full (possibly signed) URL.
                    logger.error(f"[wechatcom] image download failed: {type(e).__name__}")
                    return
            sz = fsize(image_storage)
            if sz >= 10 * 1024 * 1024:
                logger.info("[wechatcom] image too large, ready to compress, sz={}".format(sz))
                image_storage = compress_imgfile(image_storage, 10 * 1024 * 1024 - 1)
                logger.info("[wechatcom] image compressed, sz={}".format(fsize(image_storage)))
            image_storage.seek(0)
            if ".webp" in img_url:
                try:
                    image_storage = convert_webp_to_png(image_storage)
                except Exception as e:
                    logger.error(f"Failed to convert image: {e}")
                    return
            try:
                response = self.client.media.upload("image", image_storage)
                logger.debug("[wechatcom] upload image response: {}".format(response))
            except WeChatClientException as e:
                logger.error("[wechatcom] upload image failed: {}".format(e))
                return

            self.client.message.send_image(self.agent_id, receiver, response["media_id"])
            logger.info("[wechatcom] sendImage url={}, receiver={}".format(img_url, receiver))
        elif reply.type == ReplyType.IMAGE:  # 从文件读取图片
            image_storage = reply.content
            sz = fsize(image_storage)
            if sz >= 10 * 1024 * 1024:
                logger.info("[wechatcom] image too large, ready to compress, sz={}".format(sz))
                image_storage = compress_imgfile(image_storage, 10 * 1024 * 1024 - 1)
                logger.info("[wechatcom] image compressed, sz={}".format(fsize(image_storage)))
            image_storage.seek(0)
            try:
                response = self.client.media.upload("image", image_storage)
                logger.debug("[wechatcom] upload image response: {}".format(response))
            except WeChatClientException as e:
                logger.error("[wechatcom] upload image failed: {}".format(e))
                return
            self.client.message.send_image(self.agent_id, receiver, response["media_id"])
            logger.info("[wechatcom] sendImage, receiver={}".format(receiver))
        elif reply.type in (ReplyType.FILE, ReplyType.VIDEO, ReplyType.VIDEO_URL):
            # A file reply keeps the agent's prose beside the attachment, and
            # nothing else sends it for us: the shared text-before-file handling
            # in ChatChannel only covers IMAGE_URL.
            if getattr(reply, "text_content", None):
                self.client.message.send_text(self.agent_id, receiver, reply.text_content)
            self._send_file(reply, receiver)
        else:
            logger.warning("[wechatcom] unsupported reply type: {}, fallback to text".format(reply.type))
            self.client.message.send_text(self.agent_id, receiver, str(reply.content))

    def _resolve_media_path(self, path_or_url: str):
        """Resolve a ``file://`` path, URL or plain path to a local file.

        Returns ``(path, downloaded)``; ``downloaded`` is set only for a fetched
        temp file the caller must remove. Both are empty when unresolvable.
        """
        path = (path_or_url or "").strip()
        downloaded = ""
        if path.startswith("file://"):
            path = path[7:]
        if path.startswith(("http://", "https://")):
            try:
                ext = os.path.splitext(urlparse(path).path)[1] or ".bin"
                local = state_dir.tmp_file("wechatcom_file", ext)
                download_to_file(path, local, MAX_FILE_BYTES, timeout=60, max_seconds=_MAX_REMOTE_FILE_SECONDS)
                path = local
                downloaded = local
            except Exception as e:
                logger.error("[wechatcom] failed to fetch remote file: {}".format(type(e).__name__))
                return "", ""
        if not os.path.exists(path):
            logger.error("[wechatcom] file not found: {}".format(path))
            return "", ""
        return path, downloaded

    def _notify(self, receiver: str, text: str):
        """Tell the user something went wrong instead of failing silently."""
        try:
            self.client.message.send_text(self.agent_id, receiver, text)
        except Exception as e:
            logger.error("[wechatcom] failed to send notice: {}".format(type(e).__name__))

    def _fit_media_limit(self, path: str, name: str, media_type: str, receiver: str):
        """把文件压到企业微信上限以内。

        返回 (实际发送的本地路径, 实际发送的文件名)；无法发送时返回 (None, None)，
        并已经把原因告诉用户。企业微信的超限报错是 40006 invalid file size，
        上传前拦下来比让接口报错更容易解释。
        """
        limit = _WECOM_MEDIA_LIMITS.get(media_type, 20 * 1024 * 1024)
        try:
            size = os.path.getsize(path)
        except OSError as e:
            logger.error("[wechatcom] stat file failed: {} ({})".format(path, type(e).__name__))
            self._notify(receiver, _t(
                "[文件发送失败：{name} 读取失败]".format(name=name),
                "[File send failed: cannot read {name}]".format(name=name)))
            return None, None

        if size <= 0:
            logger.error("[wechatcom] empty file, skip upload: {}".format(path))
            self._notify(receiver, _t(
                "[文件发送失败：{name} 是空文件（0 字节）]".format(name=name),
                "[File send failed: {name} is empty]".format(name=name)))
            return None, None

        if size <= limit:
            return path, name

        ext = os.path.splitext(path)[1].lower()
        if ext in _PRECOMPRESSED_EXTS:
            logger.warning("[wechatcom] {} is {} > limit {}, not compressible".format(
                name, _human_size(size), _human_size(limit)))
            self._notify(receiver, _t(
                "[{name} 有 {size}，超过企业微信单个文件 {limit} 的上限，发不出去。"
                "可以改发网盘链接、拆分成多个小文件，或让同事直接从共享盘自取。]".format(
                    name=name, size=_human_size(size), limit=_human_size(limit)),
                "[{name} is {size}, above WeCom's {limit} per-file limit. "
                "Share a link or split the file instead.]".format(
                    name=name, size=_human_size(size), limit=_human_size(limit))))
            return None, None

        zip_path = ""
        try:
            zip_path = _zip_for_wecom(path)
            zipped = os.path.getsize(zip_path)
        except Exception as e:
            logger.error("[wechatcom] compress failed: {} ({})".format(name, type(e).__name__))
            self._notify(receiver, _t(
                "[{name} 有 {size}，超过企业微信 {limit} 上限，自动压缩也失败了，发不出去。]".format(
                    name=name, size=_human_size(size), limit=_human_size(limit)),
                "[{name} is {size}, above the {limit} limit and compression failed.]".format(
                    name=name, size=_human_size(size), limit=_human_size(limit))))
            return None, None

        if zipped > limit:
            logger.warning("[wechatcom] {} -> zip {} still > limit {}".format(
                name, _human_size(zipped), _human_size(limit)))
            try:
                os.remove(zip_path)
            except OSError:
                pass
            self._notify(receiver, _t(
                "[{name} 有 {size}，压缩后仍有 {zipped}，超过企业微信 {limit} 上限，发不出去。]".format(
                    name=name, size=_human_size(size), zipped=_human_size(zipped),
                    limit=_human_size(limit)),
                "[{name} is {size}; compressed it is still {zipped}, above {limit}.]".format(
                    name=name, size=_human_size(size), zipped=_human_size(zipped),
                    limit=_human_size(limit))))
            return None, None

        zip_name = os.path.splitext(name)[0] + ".zip"
        logger.info("[wechatcom] file {} ({} ) exceeds {} limit, sent as {} ({})".format(
            name, _human_size(size), _human_size(limit), zip_name, _human_size(zipped)))
        self._notify(receiver, _t(
            "[{name} 有 {size}，超过企业微信 {limit} 上限，已自动压成 {zip_name}（{zipped}）发送。]".format(
                name=name, size=_human_size(size), limit=_human_size(limit),
                zip_name=zip_name, zipped=_human_size(zipped)),
            "[{name} is {size}, above the {limit} limit; sent as {zip_name} ({zipped}).]".format(
                name=name, size=_human_size(size), limit=_human_size(limit),
                zip_name=zip_name, zipped=_human_size(zipped))))
        return zip_path, zip_name

    def _send_file(self, reply: Reply, receiver: str):
        """Upload a file or video reply and hand WeCom the media id."""
        path, downloaded = self._resolve_media_path(reply.content)
        if not path:
            self.client.message.send_text(
                self.agent_id, receiver,
                _t("[文件发送失败：找不到文件]", "[File send failed: file not found]"))
            return
        is_video = (reply.type in (ReplyType.VIDEO, ReplyType.VIDEO_URL)
                    or getattr(reply, "file_type", "") == "video")
        media_type = "video" if is_video else "file"
        # The bridge stamps the document's real name on the reply; a cloud
        # URL's last segment is a random hash and would rename the user's file.
        name = getattr(reply, "file_name", "") or os.path.basename(path)
        send_path = None
        # Nothing sweeps the managed tmp dir, so a download is removed here
        # (上游逻辑)；本地定制还会额外清理为压缩/打包产生的临时文件。
        try:
            send_path, send_name = self._fit_media_limit(path, name, media_type, receiver)
            if not send_path:
                return
            send_size = os.path.getsize(send_path)
            try:
                with open(send_path, "rb") as f:
                    response = self.client.media.upload(media_type, (send_name, f.read()))
            except WeChatClientException as e:
                logger.error("[wechatcom] upload {} failed: {} (name={}, size={})".format(
                    media_type, e, send_name, _human_size(send_size)))
                self._notify(receiver, _t(
                    "[{name} 上传到企业微信失败：{err}]".format(name=send_name, err=e),
                    "[Uploading {name} to WeCom failed: {err}]".format(name=send_name, err=e)))
                return
            media_id = (response or {}).get("media_id") if isinstance(response, dict) else None
            if not media_id:
                logger.error("[wechatcom] upload {} returned no media_id: {}".format(media_type, response))
                self._notify(receiver, _t(
                    "[{name} 上传到企业微信后没拿到素材 ID，发送失败。]".format(name=send_name),
                    "[{name} uploaded but WeCom returned no media id.]".format(name=send_name)))
                return
            if is_video:
                self.client.message.send_video(self.agent_id, receiver, media_id)
            else:
                self.client.message.send_file(self.agent_id, receiver, media_id)
            logger.info("[wechatcom] send{}={}, receiver={}".format(media_type.capitalize(), send_path, receiver))
        finally:
            if send_path and send_path != path:
                try:
                    os.remove(send_path)
                except OSError:
                    pass
            remove_download(downloaded)


class Query:
    def GET(self):
        channel = WechatComAppChannel()
        params = web.input()
        logger.info("[wechatcom] receive params: {}".format(params))
        try:
            signature = params.msg_signature
            timestamp = params.timestamp
            nonce = params.nonce
            echostr = params.echostr
            echostr = channel.crypto.check_signature(signature, timestamp, nonce, echostr)
        except (InvalidSignatureException, InvalidCorpIdException):
            raise web.Forbidden()
        return echostr

    def POST(self):
        channel = WechatComAppChannel()
        params = web.input()
        logger.info("[wechatcom] receive params: {}".format(params))
        try:
            signature = params.msg_signature
            timestamp = params.timestamp
            nonce = params.nonce
            message = channel.crypto.decrypt_message(web.data(), signature, timestamp, nonce)
        except (InvalidSignatureException, InvalidCorpIdException):
            raise web.Forbidden()
        msg = parse_message(message)
        logger.debug("[wechatcom] receive message: {}, msg= {}".format(message, msg))
        if msg.type == "event":
            if msg.event == "subscribe":
                pass
                # reply_content = subscribe_msg()
                # if reply_content:
                #     reply = create_reply(reply_content, msg).render()
                #     res = channel.crypto.encrypt_message(reply, nonce, timestamp)
                #     return res
        else:
            try:
                wechatcom_msg = WechatComAppMessage(msg, client=channel.client)
            except NotImplementedError as e:
                logger.debug("[wechatcom] " + str(e))
                return "success"
            context = channel._compose_context(
                wechatcom_msg.ctype,
                wechatcom_msg.content,
                isgroup=False,
                msg=wechatcom_msg,
            )
            if context:
                channel.produce(context)
        return "success"

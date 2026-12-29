"""
WeChat Publisher - 微信公众号发布模块

支持 Markdown 转 HTML、草稿创建、自动发布
参考 feiqingqiWechatMP 优化，集成代理支持和配置验证
"""

import os
import json
import re
import logging
import time
from pathlib import Path
import requests
from datetime import datetime
from typing import Optional, List

from src.ai_score import check_ai_score, DEFAULT_THRESHOLD
from src.config import load_config, get_wechat_config, get_publish_config
from src.proxy import get_requests_proxy, is_proxy_enabled
from src.validate_config import validate_config
from src.errors import with_retry, AppError, ErrorType
from src.monitoring import (
    count_local_drafts_today,
    record_ai_score,
    record_draft_created,
)
from src.utils import html_to_text

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


class LiveWriteBlockedInTest(RuntimeError):
    """测试进程里尝试写线上账号（建/删草稿、群发）时抛出。"""


def _assert_not_in_test_context(action: str) -> None:
    """测试进程绝不允许写线上账号。

    AGENTS.md 红线：“不要把公众号草稿箱当测试场”。
    历史上 tests/test_main.py::TestScheduler::test_run_once_returns_bool
    直接调用了真实的 run_once()，而 run_once() 会一路走到 create_draft()——
    结果是每跑一次 pytest 就往草稿箱里塞一篇真实草稿（已证实：
    01:33:13 / 01:42:48 / 14:44 的草稿均与 pytest 运行时刻一一对应）。

    pytest 在每个用例执行期间会设置 PYTEST_CURRENT_TEST，据此直接拒绝，
    避免以后任何人再写出“顺手就发了”的测试。生产链路（定时任务 / CLI）
    不带该变量，行为完全不变。
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get(
        "ALLOW_LIVE_WECHAT_IN_TEST"
    ):
        raise LiveWriteBlockedInTest(
            f"拒绝在测试进程中执行线上写操作：{action}。"
            "测试请 mock 掉发布层；确需联调请显式设 ALLOW_LIVE_WECHAT_IN_TEST=1。"
        )


class WeChatPublisher:
    """微信公众号发布器"""

    def __init__(self):
        config = load_config()
        wechat_config = get_wechat_config(config)
        publish_config = get_publish_config(config)

        self.app_id = wechat_config.get("app_id", "")
        self.app_secret = wechat_config.get("app_secret", "")
        self.author = publish_config.get("author", "AI 前沿观察")
        self.default_cover = publish_config.get("default_cover", "")
        self.default_digest = publish_config.get("default_digest", "")

        self.access_token = None
        self.token_expires_at = 0

        # 代理配置
        self.proxies = get_requests_proxy()
        self.use_proxy = is_proxy_enabled()

        # 配置验证
        self._validate_config()

        # 健康监控
        self._health_checker = None
        try:
            import src.health as health_module

            self._health_checker = health_module.get_health_checker()
        except (ImportError, AttributeError):
            pass

    def _validate_config(self):
        """验证配置"""
        validation_result = validate_config(load_config())

        if not validation_result["valid"]:
            logger.warning(f"配置验证失败: {validation_result['error_count']} 个错误")
            for error in validation_result["errors"]:
                if error.field.startswith("wechat"):
                    logger.error(f"微信配置错误: {error.message}")

        if validation_result["warnings"]:
            for warning in validation_result["warnings"]:
                logger.info(f"配置警告: {warning.message}")

    def get_access_token(self) -> Optional[str]:
        """获取访问令牌（带缓存和重试）"""
        if self.access_token and time.time() < self.token_expires_at:
            return self.access_token

        url = "https://api.weixin.qq.com/cgi-bin/token"
        params = {
            "grant_type": "client_credential",
            "appid": self.app_id,
            "secret": self.app_secret,
        }

        @with_retry(max_retries=2, delay=1.0)
        def _fetch_token():
            proxies = self.proxies if self.use_proxy else {}

            response = requests.get(url, params=params, timeout=10, proxies=proxies)
            data = response.json()

            if "access_token" in data:
                return data
            else:
                error_msg = data.get("errmsg", "Unknown error")
                error_code = data.get("errcode", -1)
                raise AppError(
                    f"获取 access_token 失败: {error_msg}",
                    error_type=ErrorType.AUTH,
                    context={"error_code": error_code},
                )

        try:
            data = _fetch_token()
            self.access_token = data["access_token"]
            expires_in = data.get("expires_in", 7200)
            self.token_expires_at = time.time() + expires_in - 300
            logger.info("Access token refreshed")
            return self.access_token
        except AppError as e:
            logger.error(f"获取 access_token 失败: {e}")
            return None
        except Exception as e:
            logger.error(f"获取 access_token 异常: {e}")
            return None

    def _clean_emoji(self, text: str) -> str:
        """移除emoji和特殊Unicode字符，避免微信API编码问题"""
        import re

        # 简单可靠方法：只保留安全字符
        safe = []
        for c in text:
            code = ord(c)
            # 保留ASCII打印字符(32-126)
            if 32 <= code <= 126:
                safe.append(c)
            # 保留中文字符(0x4e00-0x9fff)
            elif 0x4E00 <= code <= 0x9FFF:
                safe.append(c)
            # 保留换行回车
            elif code in (10, 13):
                safe.append(c)
            # 保留基本标点
            elif c in "，。！？、；：「」『』…—\"'()[]{}，.! ":
                safe.append(c)
            # 其他字符（emoji等）用空格替换
            else:
                if not safe or safe[-1] != " ":
                    safe.append(" ")

        result = "".join(safe)
        # 清理多余空格
        return re.sub(r" +", " ", result).strip()

    def create_draft(
        self,
        title: str,
        content: str,
        author: str = "",
        digest: str = "",
        cover_path: str = "",
        cover_media_id: str = "",
    ) -> Optional[str]:
        """创建草稿（带代理支持和重试）

        Args:
            cover_media_id: 预上传的封面media_id（优先于cover_path）
        """
        _assert_not_in_test_context("create_draft（创建草稿）")
        token = self.get_access_token()
        if not token:
            logger.error("Failed to get access token")
            return None

        # 清理emoji和特殊字符，避免微信API编码问题
        title = self._clean_emoji(title)
        content = self._clean_emoji(content)

        # 移除表格图片标记（不应该出现在最终内容中）
        content = content.replace("@table_image@", "").strip()
        # 清理可能产生的多余空行
        import re

        content = re.sub(r"\n{3,}", "\n\n", content)
        # 2026-12-29：正文里的本地插图（output/illustrations/...）先上传到微信
        # media/uploadimg，换成 mmbiz URL 再建草稿；上传失败就移除该 img，避免草稿里
        # 留一个微信读不到的本地路径。
        content = self._upload_local_content_images(content)

        # 记录标题和作者长度，用于调试
        final_author = author or self.author
        logger.info(f"Creating draft with title: '{title}' (length: {len(title)})")
        logger.info(
            f"Creating draft with author: '{final_author}' (length: {len(final_author)})"
        )

        article = {
            "title": title,
            "author": final_author,
            "content": content,
            "digest": self._clean_emoji(digest or self.default_digest),
            "content_source_url": "",
            "need_open_comment": 0,
            "only_fans_can_comment": 0,
        }

        # 处理封面图（可选，失败不阻断）
        thumb_media_id = None
        if cover_media_id:
            thumb_media_id = cover_media_id
            logger.info(f"使用预上传封面: {cover_media_id}")
        elif cover_path and os.path.exists(cover_path):
            try:
                media_id = self._upload_media(cover_path, "image")
                if media_id:
                    thumb_media_id = media_id
                    logger.info(f"封面图已上传: {media_id}")
                else:
                    logger.warning("封面图上传失败，将使用默认封面")
            except Exception as e:
                logger.warning(f"封面图上传异常: {e}，将使用默认封面")

        # 如果没有封面图，尝试上传一个默认封面（1x1像素PNG）
        if not thumb_media_id:
            try:
                import io
                from PIL import Image

                img = Image.new("RGB", (900, 500), color="#4a90d9")
                img_io = io.BytesIO()
                img.save(img_io, "PNG")
                img_io.seek(0)

                # 临时保存并上传
                import tempfile

                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                    tmp.write(img_io.getvalue())
                    tmp_path = tmp.name

                default_media_id = self._upload_media(tmp_path, "image")
                os.unlink(tmp_path)  # 删除临时文件

                if default_media_id:
                    thumb_media_id = default_media_id
                    logger.info(f"默认封面已上传: {default_media_id}")
                else:
                    logger.error("无法上传默认封面，草稿创建可能失败")
            except ImportError:
                logger.warning("未安装Pillow，无法生成默认封面")
            except Exception as e:
                logger.error(f"生成默认封面失败: {e}")

        # 设置封面图（如果有）
        if thumb_media_id:
            article["thumb_media_id"] = thumb_media_id
            article["thumb_media"] = thumb_media_id

        url = "https://api.weixin.qq.com/cgi-bin/draft/add"
        params = {"access_token": token}

        @with_retry(max_retries=2, delay=2.0)
        def _create_draft():
            proxies = self.proxies if self.use_proxy else {}

            # 确保内容是UTF-8编码的字符串
            import json

            article_json = json.dumps(
                {"articles": [article]}, ensure_ascii=False
            ).encode("utf-8")

            # 手动发送请求，确保正确的编码
            headers = {"Content-Type": "application/json; charset=utf-8"}
            response = requests.post(
                url,
                params=params,
                data=article_json,
                headers=headers,
                timeout=30,
                proxies=proxies,
            )
            data = response.json()
            # 微信草稿箱接口：成功时返回 {"media_id": "xxx"}，失败时返回{"errcode": xxx, "errmsg": "xxx"}
            if "media_id" in data:
                return data.get("media_id")
            elif data.get("errcode", 0) != 0:
                error_msg = data.get("errmsg", "Unknown error")
                error_code = data.get("errcode", -1)
                raise AppError(
                    f"创建草稿失败: {error_msg}",
                    error_type=ErrorType.SYSTEM,
                    context={"error_code": error_code},
                )
            else:
                # 未知响应格式
                raise AppError(
                    f"创建草稿返回未知格式: {data}", error_type=ErrorType.SYSTEM
                )
            data = response.json()
            # 微信草稿箱接口：成功时返回 {"media_id": "xxx"}，失败时返回 {"errcode": xxx, "errmsg": "xxx"}
            if "media_id" in data:
                return data.get("media_id")
            elif data.get("errcode", 0) != 0:
                error_msg = data.get("errmsg", "Unknown error")
                error_code = data.get("errcode", -1)
                raise AppError(
                    f"创建草稿失败: {error_msg}",
                    error_type=ErrorType.SYSTEM,
                    context={"error_code": error_code},
                )
            else:
                # 未知响应格式
                raise AppError(
                    f"创建草稿返回未知格式: {data}", error_type=ErrorType.SYSTEM
                )

        try:
            media_id = _create_draft()
            if media_id:
                logger.info(f"Draft created: {media_id}")
                record_draft_created(title, media_id)
                if self._health_checker:
                    self._health_checker.inc_published()
                return media_id
            else:
                if self._health_checker:
                    self._health_checker.inc_publish_failure()
                return None
        except AppError as e:
            logger.error(f"创建草稿失败: {e}")
            if self._health_checker:
                self._health_checker.inc_publish_failure()
            return None
        except Exception as e:
            logger.error(f"创建草稿异常: {e}")
            if self._health_checker:
                self._health_checker.inc_publish_failure()
            return None

    def create_image_draft(
        self,
        title: str,
        content: str,
        image_paths: List[str],
        need_open_comment: int = 1,
        only_fans_can_comment: int = 0,
    ) -> Optional[str]:
        """创建「图片消息」草稿（贴图号形式，不群发）。

        贴图号 = 微信图片消息（article_type=newspic）：多张图 + 一段短文案。
        每张图先传永久素材拿 media_id，再整体建草稿。
        上限 20 张图；title 最长 64 字。
        """
        _assert_not_in_test_context("create_image_draft（创建图片消息草稿）")
        token = self.get_access_token()
        if not token:
            logger.error("无法获取 access_token，图片草稿中止")
            return None
        if not image_paths:
            logger.error("图片消息至少需要 1 张图")
            return None
        if len(image_paths) > 20:
            logger.error(f"图片消息最多 20 张图，当前 {len(image_paths)} 张")
            return None

        image_list = []
        for p in image_paths:
            if not os.path.exists(p):
                logger.error(f"图片不存在，草稿中止: {p}")
                return None
            mid = self._upload_media_with_backoff(p)
            if not mid:
                logger.error(f"图片上传失败，草稿中止: {p}")
                return None
            image_list.append({"image_media_id": mid})
            # 永久素材接口有频控，连传多张会被断链（RemoteDisconnected）
            time.sleep(2)

        article = {
            "article_type": "newspic",
            "title": self._clean_emoji(title)[:64],
            "content": self._clean_emoji(content),
            "need_open_comment": need_open_comment,
            "only_fans_can_comment": only_fans_can_comment,
            "image_info": {"image_list": image_list},
        }

        url = "https://api.weixin.qq.com/cgi-bin/draft/add"
        params = {"access_token": token}

        @with_retry(max_retries=2, delay=2.0)
        def _create():
            proxies = self.proxies if self.use_proxy else {}
            body = json.dumps({"articles": [article]}, ensure_ascii=False).encode(
                "utf-8"
            )
            headers = {"Content-Type": "application/json; charset=utf-8"}
            response = requests.post(
                url,
                params=params,
                data=body,
                headers=headers,
                timeout=30,
                proxies=proxies,
            )
            data = response.json()
            if "media_id" in data:
                return data["media_id"]
            raise AppError(
                f"创建图片草稿失败: {data.get('errmsg', data)}",
                error_type=ErrorType.SYSTEM,
                context={"error_code": data.get("errcode", -1)},
            )

        try:
            media_id = _create()
            logger.info(f"图片草稿已创建: {media_id}")
            if self._health_checker:
                self._health_checker.inc_published()
            return media_id
        except Exception as e:
            logger.error(f"创建图片草稿异常: {e}")
            if self._health_checker:
                self._health_checker.inc_publish_failure()
            return None

    def _upload_media_with_backoff(
        self, file_path: str, attempts: int = 4
    ) -> Optional[str]:
        """上传单张永久素材，对 ConnectError / RemoteDisconnected 退避重试。

        微信「新增永久素材」有频控，连续快速上传会被服务端直接断开连接。
        """
        delay = 3.0
        for i in range(1, attempts + 1):
            mid = self._upload_media(file_path, "image")
            if mid:
                return mid
            if i < attempts:
                logger.warning(f"第 {i} 次上传失败，{delay:.0f}s 后重试: {file_path}")
                time.sleep(delay)
                delay *= 2
        return None

    def update_draft_cover(self, media_id: str, thumb_media_id: str) -> bool:
        """更新草稿封面图"""
        _assert_not_in_test_context("update_draft_cover（改草稿）")
        token = self.get_access_token()
        if not token:
            return False
        url = "https://api.weixin.qq.com/cgi-bin/draft/update"
        params = {"access_token": token}
        payload = {
            "media_id": media_id,
            "index": 0,
            "articles": {
                "thumb_media_id": thumb_media_id,
            },
        }
        try:
            proxies = self.proxies if self.use_proxy else {}
            resp = requests.post(
                url, params=params, json=payload, timeout=15, proxies=proxies
            )
            data = resp.json()
            if data.get("errcode", -1) == 0:
                logger.info(f"Draft cover updated: {media_id}")
                return True
            else:
                logger.error(f"Update draft cover failed: {data}")
                return False
        except Exception as e:
            logger.error(f"Error updating draft cover: {e}")
            return False

    def _upload_media(self, file_path: str, media_type: str = "image") -> Optional[str]:
        """上传媒体文件到永久素材（带重试）

        注意：这会向账号永久素材库真实写入，测试进程内一并拒绝。
        """
        _assert_not_in_test_context("_upload_media（上传永久素材）")
        token = self.get_access_token()
        if not token:
            return None

        # 微信草稿箱需要永久素材的media_id，使用material/add_material接口
        url = "https://api.weixin.qq.com/cgi-bin/material/add_material"
        params = {"access_token": token, "type": media_type}

        @with_retry(max_retries=2, delay=1.0)
        def _upload():
            proxies = self.proxies if self.use_proxy else {}
            with open(file_path, "rb") as f:
                files = {"media": f}
                response = requests.post(
                    url, params=params, files=files, timeout=30, proxies=proxies
                )
            data = response.json()
            if "media_id" in data:
                logger.info(f"永久素材上传成功: {data['media_id']}")
                return data["media_id"]
            else:
                error_msg = data.get("errmsg", "Unknown error")
                raise AppError(f"上传永久素材失败: {error_msg}")

        try:
            return _upload()
        except Exception as e:
            logger.error(f"Error uploading media: {e}")
            return None

    def _resolve_local_image(self, src: str) -> Optional[Path]:
        """把正文 img src 解析成本地文件：支持 cwd 相对、output/ 相对。"""
        from urllib.parse import unquote

        raw = unquote(str(src or "").strip())
        if not raw or raw.startswith(("http://", "https://", "data:")):
            return None
        candidates = [Path(raw), Path("output") / raw]
        try:
            root = Path(__file__).resolve().parents[1]
            candidates += [root / raw, root / "output" / raw]
        except Exception:
            pass
        for p in candidates:
            if p.is_file():
                return p
        return None

    def _upload_local_content_images(self, content: str) -> str:
        """上传正文里的本地图片并替换 src；失败移除该 img 标签。"""
        import html as _html

        img_re = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\'][^>]*>', re.I)

        def repl(m):
            src = _html.unescape(m.group(1))
            if src.startswith(("http://", "https://", "data:")):
                return m.group(0)
            path = self._resolve_local_image(src)
            if not path:
                return m.group(0)
            url = self._upload_article_image(str(path))
            if not url:
                logger.warning(f"正文插图上传失败，移除该图: {src}")
                return ""
            return m.group(0).replace(m.group(1), url)

        return img_re.sub(repl, content)

    def _upload_article_image(self, file_path: str) -> Optional[str]:
        """上传文章配图，返回可嵌入内容的URL"""
        token = self.get_access_token()
        if not token:
            return None

        url = "https://api.weixin.qq.com/cgi-bin/media/uploadimg"
        params = {"access_token": token}

        @with_retry(max_retries=2, delay=1.0)
        def _upload():
            proxies = self.proxies if self.use_proxy else {}
            with open(file_path, "rb") as f:
                files = {"media": f}
                response = requests.post(
                    url, params=params, files=files, timeout=60, proxies=proxies
                )
            data = response.json()
            if "url" in data:
                return data["url"]
            else:
                error_msg = data.get("errmsg", "Unknown error")
                raise AppError(f"上传文章图片失败: {error_msg}")

        try:
            return _upload()
        except Exception as e:
            logger.error(f"Error uploading article image: {e}")
            return None

    def markdown_to_html(self, markdown_text: str) -> str:
        """Markdown 转 HTML（微信公众号兼容，增强排版）"""
        html = markdown_text

        # ===== 处理特殊元素：提示框 =====
        def convert_info_boxes(html_text):
            patterns = {
                r":::info\s*\n(.*?):::": r'<div style="background: #e8f4fd; border-left: 4px solid #3498db; padding: 15px 20px; margin: 20px 0; border-radius: 0 8px 8px 0; line-height: 1.8;"><div style="font-weight: 600; color: #3498db; margin-bottom: 8px;">💡 提示</div>\1</div>',
                r":::warning\s*\n(.*?):::": r'<div style="background: #fff3cd; border-left: 4px solid #f39c12; padding: 15px 20px; margin: 20px 0; border-radius: 0 8px 8px 0; line-height: 1.8;"><div style="font-weight: 600; color: #f39c12; margin-bottom: 8px;">⚠️ 注意</div>\1</div>',
                r":::tip\s*\n(.*?):::": r'<div style="background: #d4edda; border-left: 4px solid #28a745; padding: 15px 20px; margin: 20px 0; border-radius: 0 8px 8px 0; line-height: 1.8;"><div style="font-weight: 600; color: #28a745; margin-bottom: 8px;">💎 技巧</div>\1</div>',
                r":::success\s*\n(.*?):::": r'<div style="background: #d1ecf1; border-left: 4px solid #17a2b8; padding: 15px 20px; margin: 20px 0; border-radius: 0 8px 8px 0; line-height: 1.8;"><div style="font-weight: 600; color: #17a2b8; margin-bottom: 8px;">✅ 成功</div>\1</div>',
            }
            for pattern, replacement in patterns.items():
                html_text = re.sub(pattern, replacement, html_text, flags=re.DOTALL)
            return html_text

        html = convert_info_boxes(html)

        # ===== 处理评分星级 =====
        html = re.sub(
            r"\[rating:\s*([\d.]+)\]",
            lambda m: f'<span style="color: #f39c12;">{"★" * int(float(m.group(1))) + "☆" * (5 - int(float(m.group(1))))}</span>',
            html,
        )
        html = re.sub(
            r"\[评分:\s*([★☆]+)\]", r'<span style="color: #f39c12;">\1</span>', html
        )

        # ===== 标题样式（更好的视觉层次）=====
        # h3: 小标题
        html = re.sub(
            r"^### (.*?)$",
            r'<h3 style="font-size: 18px; color: #2c3e50; margin: 28px 0 18px; font-weight: 600; line-height: 1.6; display: flex; align-items: center;"><span style="background: #3498db; color: #fff; padding: 2px 8px; border-radius: 4px; font-size: 14px; margin-right: 10px;">→</span>\1</h3>',
            html,
            flags=re.MULTILINE,
        )

        # h2: 中标题 - 带渐变左边框和背景
        html = re.sub(
            r"^## (.*?)$",
            r'<h2 style="font-size: 22px; color: #2c3e50; margin: 40px 0 22px; padding: 12px 18px; border-left: 5px solid #3498db; background: linear-gradient(to right, #ebf5fb, transparent); line-height: 1.6; border-radius: 0 8px 8px 0;">\1</h2>',
            html,
            flags=re.MULTILINE,
        )

        # h1: 大标题 - 居中显示
        html = re.sub(
            r"^# (.*?)$",
            r'<h1 style="font-size: 26px; color: #1a1a1a; margin: 45px 0 30px; text-align: center; font-weight: 700; line-height: 1.4; padding-bottom: 15px; border-bottom: 3px solid #3498db;">\1</h1>',
            html,
            flags=re.MULTILINE,
        )

        # ===== 加粗和斜体 =====
        html = re.sub(
            r"\*\*(.*?)\*\*",
            r'<strong style="font-weight: 600; color: #2c3e50;">\1</strong>',
            html,
        )
        html = re.sub(
            r"\*(.*?)\*",
            r'<em style="color: #7f8c8d; font-style: italic;">\1</em>',
            html,
        )

        # ===== 链接（微信友好的样式）=====
        html = re.sub(
            r"\[(.*?)\]\((.*?)\)",
            r'<a href="\2" style="color: #3498db; text-decoration: none; border-bottom: 2px solid #3498db; padding-bottom: 2px;">\1</a>',
            html,
        )

        # ===== 引用块（更美观的样式）=====
        html = re.sub(
            r"^> (.*?)$",
            r'<blockquote style="background: #f8f9fa; border-left: 4px solid #3498db; padding: 18px 22px; margin: 25px 0; color: #555; font-style: normal; line-height: 1.9; border-radius: 0 10px 10px 0; box-shadow: 0 2px 8px rgba(0,0,0,0.05);">\1</blockquote>',
            html,
            flags=re.MULTILINE,
        )

        # ===== 分隔线（更精致的样式）=====
        html = re.sub(
            r"^---$",
            r'<hr style="border: none; height: 2px; background: linear-gradient(to right, transparent, #3498db, transparent); margin: 45px 0;">',
            html,
            flags=re.MULTILINE,
        )

        # ===== 列表项（更好的样式）=====
        # 无序列表
        html = re.sub(
            r"^[-*] (.*?)$",
            r'<div style="margin: 10px 0; padding-left: 28px; position: relative; line-height: 1.8;"><span style="position: absolute; left: 0; color: #3498db; font-size: 18px;">•</span>\1</div>',
            html,
            flags=re.MULTILINE,
        )

        # 有序列表 (数字)
        html = re.sub(
            r"^(\d+)\. (.*?)$",
            r'<div style="margin: 10px 0; padding-left: 28px; position: relative; line-height: 1.8;"><span style="position: absolute; left: 0; background: #3498db; color: #fff; width: 20px; height: 20px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 600;">\1</span>\2</div>',
            html,
            flags=re.MULTILINE,
        )

        # ===== 表格处理：极简版 - 微信兼容 =====
        def convert_tables(html_text):
            lines = html_text.split("\n")
            result = []
            table_rows = []
            in_table = False

            for line in lines:
                stripped = line.strip()

                # 检测表格行
                if (
                    stripped.startswith("|")
                    and stripped.endswith("|")
                    and stripped.count("|") >= 3
                ):
                    table_rows.append(stripped)
                    in_table = True
                else:
                    if in_table and table_rows:
                        # 处理表格
                        if len(table_rows) >= 2:
                            table_html = build_html_table(table_rows)
                            result.append(table_html)
                        else:
                            result.append("\n".join(table_rows))
                        table_rows = []
                        in_table = False
                    result.append(line)

            # 处理末尾的表格
            if table_rows:
                if len(table_rows) >= 2:
                    table_html = build_html_table(table_rows)
                    result.append(table_html)
                else:
                    result.append("\n".join(table_rows))

            return "\n".join(result)

        def build_html_table(rows):
            if len(rows) < 2:
                return "\n".join(rows)

            # 解析表头（第一行）
            first_row = rows[0].strip()
            if not (first_row.startswith("|") and first_row.endswith("|")):
                return "\n".join(rows)

            headers = [c.strip() for c in first_row.split("|")[1:-1]]
            col_count = len(headers)

            if col_count == 0:
                return "\n".join(rows)

            # 生成HTML表格 - 极简版，微信兼容
            html = [
                '<table style="width:100%;border-collapse:collapse;border:1px solid #4a90d9;font-size:14px;">'
            ]
            html.append('<thead style="background:#4a90d9;color:#fff;">')
            html.append("<tr>")
            for h in headers:
                html.append(
                    f'<th style="padding:10px 8px;text-align:center;font-weight:600;border:1px solid #ddd;">{h}</th>'
                )
            html.append("</tr>")
            html.append("</thead>")
            html.append("<tbody>")

            # 数据行（从第二行开始，跳过分隔线）
            for row_idx, row in enumerate(rows[1:], 1):
                stripped = row.strip()
                if not (stripped.startswith("|") and stripped.endswith("|")):
                    continue
                # 跳过分隔线
                content = stripped.replace("|", " ").strip()
                is_sep = False
                if content:
                    clean = content.replace("-", "").replace(":", "").replace(" ", "")
                    if clean == "" and len(content) >= 2:
                        is_sep = True
                if is_sep:
                    continue

                cells = [c.strip() for c in stripped.split("|")[1:-1]]
                if len(cells) != col_count:
                    continue

                bg = "#f9f9f9" if row_idx % 2 == 0 else "#fff"
                html.append(f'<tr style="background:{bg};">')
                for cell in cells:
                    html.append(
                        f'<td style="padding:8px 6px;text-align:center;border:1px solid #ddd;font-size:13px;">{cell}</td>'
                    )
                html.append("</tr>")

            html.append("</tbody>")
            html.append("</table>")

            return "\n".join(html)

        html = convert_tables(html)

        # ===== 段落处理 =====
        html = re.sub(
            r"\n\n",
            r'</p><p style="margin: 20px 0; line-height: 2; font-size: 16px; color: #333;">',
            html,
        )
        html = (
            '<p style="margin: 20px 0; line-height: 2; font-size: 16px; color: #333;">'
            + html
            + "</p>"
        )

        # ===== 清理空段落 =====
        html = re.sub(r'<p style="[^"]*"></p>', r"", html)
        html = re.sub(r'<p style="[^"]*">(\s*<h[123])', r"\1", html)
        html = re.sub(r"(</h[123]>)\s*</p>", r"\1", html)
        html = re.sub(r'<p style="[^"]*">(\s*<hr)', r"\1", html)
        html = re.sub(r"(</hr>)\s*</p>", r"\1", html)
        html = re.sub(r'<p style="[^"]*">(\s*<blockquote)', r"\1", html)
        html = re.sub(r"(</blockquote>)\s*</p>", r"\1", html)
        html = re.sub(r'<p style="[^"]*">(\s*<div)', r"\1", html)
        html = re.sub(r"(</div>)\s*</p>", r"\1", html)

        return html

    def export_html(
        self,
        content: str,
        title: str,
        output_dir: str = "output",
        content_is_html: bool = False,
    ) -> str:
        """导出为完整的 HTML 文件（预览用）。

        content_is_html=True 时 content 已是渲染好的微信 HTML（如 editorial_template
        的产出），不再做 Markdown 转换，直接包一层预览外壳。
        """
        import os

        os.makedirs(output_dir, exist_ok=True)

        today = datetime.now().strftime("%Y%m%d")
        filename = f"{output_dir}/article_{today}.html"

        html_content = content if content_is_html else self.markdown_to_html(content)

        full_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{title}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Helvetica Neue", Arial, sans-serif; max-width: 677px; margin: 0 auto; padding: 20px; color: #333; background-color: #f5f7fa; }}
        h1, h2, h3 {{ margin: 20px 0; }}
        p {{ line-height: 1.8; margin: 15px 0; }}
        a {{ color: #1a73e8; }}
        blockquote {{ border-left: 3px solid #ddd; padding-left: 15px; color: #666; }}
        hr {{ border: none; border-top: 1px solid #eee; margin: 30px 0; }}
    </style>
</head>
<body>
<div style="background: #fff; border-radius: 12px; padding: 25px 30px; box-shadow: 0 2px 15px rgba(0,0,0,0.08); margin: 20px 0;">
{html_content}
</div>
</body>
</html>"""

        with open(filename, "w", encoding="utf-8") as f:
            f.write(full_html)

        logger.info(f"HTML exported: {filename}")
        return filename

    def list_drafts(self, offset: int = 0, count: int = 20) -> list:
        """获取草稿列表，返回 [(title, media_id), ...]

        注意：draft/batchget 的标题在 content.news_item[0].title，不在 content.title
        （后者恒为缺失，早期版本读错键导致所有草稿都显示“(无标题)”）。
        """
        token = self.get_access_token()
        if not token:
            return []
        url = "https://api.weixin.qq.com/cgi-bin/draft/batchget"
        params = {"access_token": token}
        try:
            proxies = self.proxies if self.use_proxy else {}
            response = requests.post(
                url,
                params=params,
                json={"offset": offset, "count": count, "no_content": 0},
                timeout=30,
                proxies=proxies,
            )
            # 微信此接口返回 text/plain 且不带 charset，requests 会按 ISO-8859-1
            # 解码，中文标题会变乱码；显式按 UTF-8 解码。
            response.encoding = "utf-8"
            data = response.json()
            items = data.get("item", [])
            result = []
            for it in items:
                m = it.get("media_id", "")
                c = it.get("content", {}) or {}
                news = c.get("news_item") or []
                first = news[0] if news else {}
                t = (first.get("title") or c.get("title") or "(无标题)").strip()
                result.append((t, m))
            return result
        except Exception as e:
            logger.error(f"列举草稿失败: {e}")
            return []

    def delete_draft(self, media_id: str) -> bool:
        """删除指定草稿"""
        _assert_not_in_test_context("delete_draft（删除草稿）")
        token = self.get_access_token()
        if not token or not media_id:
            return False
        url = "https://api.weixin.qq.com/cgi-bin/draft/delete"
        params = {"access_token": token}
        try:
            proxies = self.proxies if self.use_proxy else {}
            response = requests.post(
                url,
                params=params,
                json={"media_id": media_id},
                timeout=30,
                proxies=proxies,
            )
            data = response.json()
            if data.get("errcode", 0) == 0:
                return True
            logger.error(f"删除草稿失败: {data.get('errmsg')}")
            return False
        except Exception as e:
            logger.error(f"删除草稿异常: {e}")
            return False

    def publish_draft(self, media_id: str) -> Optional[str]:
        """发布草稿（群发，强操作，需用户逐次明确授权）"""
        _assert_not_in_test_context("publish_draft（群发）")
        token = self.get_access_token()
        if not token:
            return None

        url = "https://api.weixin.qq.com/cgi-bin/draft/publish"
        params = {"access_token": token}

        @with_retry(max_retries=2, delay=2.0)
        def _publish():
            proxies = self.proxies if self.use_proxy else {}
            response = requests.post(
                url,
                params=params,
                json={"media_id": media_id},
                timeout=30,
                proxies=proxies,
            )
            data = response.json()
            if data.get("errcode", 0) == 0:
                return data.get("publish_id")
            else:
                error_msg = data.get("errmsg", "Unknown error")
                raise AppError(f"发布失败: {error_msg}")

        try:
            return _publish()
        except Exception as e:
            logger.error(f"发布异常: {e}")
            return None


def count_drafts_created_today() -> int:
    """今天已经建了几篇草稿。取本地台账与微信未发布草稿数的较大值。

    AGENTS.md 红线：“一次会话/一天内，禁止创建超过 1 篇正式内容草稿”。
    定时任务每天自动跑，当天已手动发过就必须能自己发现并让路。

    两个信号缺一不可：draft/batchget 只返回**未发布**的草稿（发出去或删掉就不在列表里），
    本地台账又能覆盖到“台账写过但对方已处理后端数据”的情况。
    """
    local = count_local_drafts_today()
    remote = 0
    try:
        publisher = WeChatPublisher()
        token = publisher.get_access_token()
        if not token:
            logger.warning("拿不到 access_token，只看本地台账")
        else:
            resp = requests.post(
                "https://api.weixin.qq.com/cgi-bin/draft/batchget",
                params={"access_token": token},
                json={"offset": 0, "count": 20, "no_content": 1},
                timeout=15,
            ).json()
            if resp.get("errcode"):
                logger.warning(f"草稿列表接口报错，只看本地台账: {resp}")
            else:
                today = datetime.now().strftime("%Y-%m-%d")
                remote = sum(
                    1
                    for item in resp.get("item", [])
                    if datetime.fromtimestamp(item.get("update_time", 0)).strftime(
                        "%Y-%m-%d"
                    )
                    == today
                )
    except Exception as e:
        logger.warning(f"查微信未发布草稿数失败，只看本地台账: {e}")

    if remote > local:
        logger.warning(
            f"微信侧未发布草稿 {remote} 篇 > 本地台账 {local} 篇（有人手动建过？）"
        )
    return max(local, remote)


def _title_not_in_body(title: str, plain_text: str) -> bool:
    """标题与正文对不上？（防止把 A 篇的标题配到 B 篇的正文上）

    2026-10-10 真实事故：复用 output/article_*.html 发草稿时，标题是手写的、
    正文已被另一次运行覆盖，结果草稿箱里标题写 GPT-5、正文却是另一篇。
    """
    norm = lambda s: re.sub(r"\s+", "", s or "")  # noqa: E731
    return bool(title) and norm(title) not in norm(plain_text)


def _normalize_cover_for_wechat(cover_path: str) -> str:
    """把封面重编成微信封面推荐的 900×383；失败返回空串（不掩盖原错误）。"""
    try:
        from pathlib import Path as _Path

        from PIL import Image

        path = _Path(cover_path)
        out = path.with_name(f"{path.stem}_900x383.jpg")
        with Image.open(path) as img:
            img.convert("RGB").resize((900, 383), Image.Resampling.LANCZOS).save(
                out, "JPEG", quality=88, optimize=True
            )
        return str(out)
    except Exception as e:
        logger.warning(f"封面重编码失败，放弃这次兜底: {e}")
        return ""


def publish_article(
    title: str,
    content: str,
    author: str = "",
    digest: str = "",
    cover_path: str = "",
    auto_publish: bool = False,
    export_html: bool = True,
    content_is_html: bool = False,
    ai_threshold: float = DEFAULT_THRESHOLD,
) -> bool:
    """发布文章

    Args:
        content_is_html: content 是否已是渲染好的微信 HTML（如 editorial_template 产出），
            为 True 时跳过 Markdown 转换。
        ai_threshold: AI 味分数上限，超过即拒绝发布（AGENTS.md：低质内容会触发
            平台降权）。检测逻辑来自 Easel 的 src/ai_score.py。
    """
    # 所有发布路径（scheduler / main / unified_publisher）都汇到这里，门禁放这里才拦得住。
    # content_is_html 时先剥标签：HTML 会稀释句长/标点分析，把 AI 味洗白。
    gate_text = html_to_text(content) if content_is_html else content
    if content_is_html and _title_not_in_body(title, gate_text):
        # 只告警不拦截：有些排版确实不在正文里复现标题
        logger.warning(
            f"标题可能不属于这篇正文（正文里找不到标题）: {title!r}。"
            "先确认再发，否则草稿箱里会是标题/正文错配。"
        )
    passed, report = check_ai_score(gate_text, threshold=ai_threshold)
    record_ai_score("publish_gate", title, report, ai_threshold, passed)
    if not passed:
        logger.error(
            f"AI 味门禁拒绝发布：{report['total_score']}/{ai_threshold} "
            f"套话={report['hit_phrases']} 高频词={report['hit_vocab']}。"
            "请按 docs/anti-ai-checklist.md 改写后重试。"
        )
        return False

    publisher = WeChatPublisher()
    html_content = content if content_is_html else publisher.markdown_to_html(content)

    if export_html:
        publisher.export_html(content, title, content_is_html=content_is_html)

    if not publisher.app_id or publisher.app_id == "your_app_id_here":
        logger.warning("WeChat not configured, skipping publish")
        today = datetime.now().strftime("%Y%m%d")
        with open(f"output/article_{today}.md", "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"Article saved to output/article_{today}.md")
        return True

    media_id = publisher.create_draft(
        title=title,
        content=html_content,
        author=author,
        digest=digest,
        cover_path=cover_path,
    )

    if not media_id and cover_path:
        # 封面被微信判“尺寸不合法/裁剪失败”时，正文其实没问题：
        # 2026-10-28 10:30 定时任务就死在这一步，1440×810 的原图换成 900×383 就过了。
        # 只在这条失败路径上重试，正常发布的封面不动。
        safe_cover = _normalize_cover_for_wechat(cover_path)
        if safe_cover:
            logger.warning(
                f"建草稿失败，改用 {safe_cover} 重试一次"
                "（原因见上文日志：可能是封面尺寸，也可能是 token/IP 白名单/网络）"
            )
            media_id = publisher.create_draft(
                title=title,
                content=html_content,
                author=author,
                digest=digest,
                cover_path=safe_cover,
            )

    if not media_id:
        logger.error("Failed to create draft")
        return False

    if auto_publish:
        publish_id = publisher.publish_draft(media_id)
        if publish_id:
            logger.info(f"Article published! ID: {publish_id}")
            return True
        return False

    logger.info(f"Draft created: {media_id}")
    logger.info("Login to mp.weixin.qq.com to publish")
    return True

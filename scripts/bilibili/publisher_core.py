"""
B站发布器核心模块

包含所有发布相关的核心功能：
- 视频发布
- 标题/简介填写
- 标签处理
- 分区选择
- 封面上传
- 发布按钮点击
"""

import json
import os
import sys
import time
from typing import Any

# 添加父目录到路径
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(SCRIPT_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

from opc_publish_guard import before_submit, check_fill
from core.base_publisher import BasePublisher
from core.cdp_client import CDPClient, CDPError
from core.login_manager import LoginManager
from core.ui_automator import UIAutomator
from .config import *


class BilibiliPublisherCore(BasePublisher):
    """
    B站发布器核心

    提供完整的发布功能：
    - 视频发布
    - 标题/简介填写
    - 标签处理
    - 分区选择
    - 封面上传
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9222,
        timing_jitter: float = 0.25,
        account_name: str | None = None,
    ):
        """
        初始化 B站发布器

        Args:
            host: CDP 服务地址
            port: CDP 服务端口
            timing_jitter: 时间抖动比例
            account_name: 账号名称
        """
        # 调用基类初始化
        super().__init__(host, port, timing_jitter, account_name)

        # 初始化核心组件
        self.cdp = CDPClient(host, port, timing_jitter)
        self.login = LoginManager(
            self.cdp,
            account_name=account_name or "default",
            cache_ttl_hours=DEFAULT_LOGIN_CACHE_TTL_HOURS,
            cache_file=LOGIN_CACHE_FILE,
        )
        self.ui = UIAutomator(self.cdp)

    # ========================================================================
    # 连接管理
    # ========================================================================

    def connect(self, reuse_existing_tab: bool = False):
        """连接到 Chrome"""
        self.cdp.connect(
            target_url_prefix=BILIBILI_CREATOR_URL_PREFIX,
            reuse_existing_tab=reuse_existing_tab,
            default_url=BILIBILI_CREATOR_URL,
        )

    def disconnect(self):
        """断开连接"""
        self.cdp.disconnect()

    # ========================================================================
    # 登录管理
    # ========================================================================

    def check_login(self) -> bool:
        """检查登录状态"""
        if not self.cdp.ws:
            raise CDPError("未连接，请先调用 connect()")

        current_url = self.cdp.get_current_url()
        if not current_url.startswith(BILIBILI_CREATOR_URL_PREFIX):
            self.cdp.navigate(BILIBILI_CREATOR_URL)
            self.cdp.sleep(PAGE_LOAD_WAIT)

        current_url = self.cdp.get_current_url()
        print(f"[Bilibili] 当前 URL: {current_url}")
        if "login" in current_url.lower() or "passport" in current_url.lower():
            print("[Bilibili] 未登录：上传页跳转到登录页")
            return False

        has_login_indicator = self.ui.wait_for_element(
            SELECTORS["login_indicator"],
            timeout=2,
        )
        page_state = self.cdp.evaluate("""
            (() => {
                const text = document.body ? document.body.innerText : '';
                return {
                    hasUploadInput: !!document.querySelector('input[type="file"]'),
                    hasUploadShell: text.includes('上传视频')
                        || text.includes('投稿')
                        || text.includes('上传稿件'),
                    hasLoginText: text.includes('登录')
                        && (text.includes('扫码') || text.includes('密码') || text.includes('验证码'))
                };
            })()
        """) or {}

        logged_in = bool(
            has_login_indicator
            or (
                (page_state.get("hasUploadInput") or page_state.get("hasUploadShell"))
                and not page_state.get("hasLoginText")
            )
        )
        print("[Bilibili] 已登录" if logged_in else "[Bilibili] 未登录")
        return logged_in

    def open_login_page(self):
        """打开登录页面"""
        if not self.cdp.ws:
            raise CDPError("未连接，请先调用 connect()")

        self.cdp.navigate(BILIBILI_CREATOR_URL)
        self.cdp.sleep(PAGE_LOAD_WAIT)
        print("[Bilibili] 请在浏览器中扫码登录")

    def clear_cookies(self):
        """清除 Cookie"""
        self.login.clear_cookies(COOKIE_DOMAIN)

    # ========================================================================
    # 发布功能
    # ========================================================================

    def publish(
        self,
        title: str,
        content: str,
        image_paths: list[str] | None = None,
        auto_publish: bool = True,
    ) -> dict[str, Any]:
        """
        发布图文内容（B站主要是视频平台）

        Args:
            title: 标题
            content: 正文
            image_paths: 图片路径列表
            auto_publish: 是否自动点击发布按钮

        Returns:
            dict: 发布结果
        """
        return {
            "status": "error",
            "message": "B站主要支持视频发布，请使用 publish_video 方法",
        }

    def publish_video(
        self,
        title: str,
        content: str,
        video_path: str,
        cover_path: str | None = None,
        auto_publish: bool = True,
    ) -> dict[str, Any]:
        """
        发布视频内容

        Args:
            title: 标题
            content: 简介
            video_path: 视频文件路径
            cover_path: 封面图片路径（可选）
            auto_publish: 是否自动点击发布按钮

        Returns:
            dict: 发布结果
        """
        if not self.cdp.ws:
            raise CDPError("未连接，请先调用 connect()")

        if not video_path:
            raise CDPError("B站发布视频需要提供视频文件")

        check_fill(self, title, content, video_path, cover_path, auto_publish)
        try:
            # 1. 导航到发布页面
            current_url = self.cdp.get_current_url()
            if not current_url.startswith(BILIBILI_CREATOR_URL_PREFIX):
                self.cdp.navigate(BILIBILI_CREATOR_URL)
                self.cdp.sleep(PAGE_LOAD_WAIT)

            # 2. 发布页残留未提交视频时禁止继续上传，避免堆积草稿或批量误发。
            self._assert_no_existing_local_drafts()

            # 3. 上传视频
            self._upload_video(video_path)

            # 4. 填写标题（视频上传后立即可填写，无需等待处理完成）
            self._fill_title(title)

            # 4. 填写简介
            self._fill_content(content)

            # 5. 固定选择 B站创作声明，这是投稿页必填项。
            self._select_declaration(BILIBILI_DEFAULT_DECLARATION)

            # 6. 固定选择 OPC 默认 B站分区，避免平台按标签自动推荐到“人工智能”。
            self._select_category(BILIBILI_DEFAULT_CATEGORY)

            # 7. 上传封面（如果提供）
            if cover_path:
                self._upload_cover(cover_path)

            # 8. 等待视频处理完成并发布（仅在需要发布时等待）
            if auto_publish:
                self._wait_video_processing()
                self._click_publish()
                return {
                    "status": "success",
                    "publish_status": "CLICKED_AWAITING_TERMINAL_CHECK",
                    "message": "已点击，待核验平台终态",
                }
            else:
                return {"status": "success", "message": "视频内容已填写完成，等待手动发布"}

        except Exception as e:
            return {"status": "error", "message": f"发布失败: {str(e)}"}

    # ========================================================================
    # 内部辅助方法
    # ========================================================================

    def _assert_no_existing_local_drafts(self):
        """上传前阻止 B站本地未提交视频继续累积或进入批量投稿。"""
        state = self.cdp.evaluate(r"""
            (() => {
                const text = document.body ? document.body.innerText : '';
                const match = text.match(/本地浏览器存在\s*(\d+)\s*个未提交的视频/);
                return {
                    count: match ? Number(match[1]) : 0,
                    batchMode: text.includes('将以下所有视频')
                        && text.includes('添加视频')
                        && text.includes('上传完成'),
                };
            })()
        """) or {}

        count = int(state.get("count") or 0)
        if count > 0:
            raise CDPError(
                f"B站发布页已有 {count} 个未提交视频；"
                "为防止重复上传或批量误发，已在上传前停止"
            )
        if state.get("batchMode"):
            raise CDPError(
                "B站当前处于未提交视频批量编辑页；"
                "为防止重复上传或批量误发，已在上传前停止"
            )

    def _upload_video(self, video_path: str):
        """上传视频"""
        print(f"[Bilibili] 上传视频: {video_path}")

        # 查找文件输入框
        file_input = self.ui.find_element(SELECTORS["video_upload_input"])
        if not file_input:
            # 尝试备用选择器
            file_input = self.ui.find_element(SELECTORS["video_upload_input_name"])

        if not file_input:
            raise CDPError("未找到视频上传输入框")

        # 设置文件路径
        self.cdp.send("DOM.setFileInputFiles", {
            "files": [video_path],
            "nodeId": file_input["nodeId"],
        })

        self.cdp.sleep(UPLOAD_WAIT)
        print("[Bilibili] 视频上传中...")

    def _read_publish_button_state(self, *, click: bool = False) -> dict[str, Any]:
        """读取 B站主投稿按钮状态，并可在同一判断中点击一次。"""
        if click:
            before_submit(self)
        return self.cdp.evaluate(f"""
            (() => {{
                const wanted = '立即投稿';
                const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                const isVisible = (el) => {{
                    const style = window.getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && style.opacity !== '0'
                        && rect.width > 0
                        && rect.height > 0;
                }};
                const candidates = Array.from(document.querySelectorAll(
                    'button, [role="button"], .submit-add'
                )).filter((el) => normalize(el.textContent) === wanted);
                if (!candidates.length) {{
                    return {{ status: 'missing', reason: '未找到立即投稿按钮' }};
                }}
                const matches = candidates.filter(isVisible);
                if (matches.length > 1) return {{ status: "ambiguous", reason: "投稿按钮不唯一" }};
                const visible = matches[0];
                if (!visible) {{
                    return {{ status: 'hidden', reason: '立即投稿按钮不可见' }};
                }}
                const control = visible.matches('button, [role="button"]')
                    ? visible
                    : (visible.closest('button, [role="button"]') || visible);
                const style = window.getComputedStyle(control);
                const disabled = Boolean(control.disabled)
                    || control.getAttribute('aria-disabled') === 'true'
                    || control.classList.contains('disabled')
                    || style.pointerEvents === 'none';
                if (disabled) {{
                    return {{ status: 'disabled', reason: '立即投稿按钮尚未启用' }};
                }}
                if (!{str(click).lower()}) {{
                    return {{ status: 'ready', reason: '立即投稿按钮可用' }};
                }}
                control.scrollIntoView({{ block: 'center' }});
                control.click();
                return {{
                    status: 'clicked',
                    reason: '已点击立即投稿',
                    clicked: true,
                }};
            }})()
        """) or {"status": "unknown", "reason": "投稿按钮状态读取失败"}

    def _wait_video_processing(self):
        """等待平台主投稿按钮进入可见且启用的权威可投稿状态。"""
        print("[Bilibili] 等待进入可投稿状态...")

        start_time = time.time()
        last_state = {"status": "unknown", "reason": "尚未读取投稿按钮状态"}
        while time.time() - start_time < VIDEO_PROCESS_TIMEOUT:
            last_state = self._read_publish_button_state()
            if last_state.get("status") == "ready":
                print("[Bilibili] 已进入可投稿状态")
                return
            self.cdp.sleep(VIDEO_PROCESS_POLL)

        reason = last_state.get("reason") or last_state.get("status") or "未知原因"
        raise CDPError(
            f"等待可投稿状态超时（{VIDEO_PROCESS_TIMEOUT}秒）: {reason}"
        )

    def _fill_title(self, title: str):
        """填写标题"""
        print(f"[Bilibili] 填写标题: {title}")

        self.ui.fill_input(
            SELECTORS["title_input"],
            title,
            clear_first=True,
        )

        self.cdp.sleep(ACTION_INTERVAL)

    def _fill_content(self, content: str):
        """填写简介"""
        print(f"[Bilibili] 填写简介: {content[:50]}...")

        # 智能判断编辑器类型
        is_contenteditable = self.cdp.evaluate(f"""
            (() => {{
                const el = document.querySelector({json.dumps(SELECTORS["content_input"])});
                return el && el.getAttribute('contenteditable') === 'true';
            }})()
        """)

        if is_contenteditable:
            self.ui.fill_contenteditable(
                SELECTORS["content_input"],
                content,
                clear_first=True,
            )
        else:
            self.ui.fill_input(
                SELECTORS["content_input"],
                content,
                clear_first=True,
            )

        self.cdp.sleep(ACTION_INTERVAL)

    def _select_declaration(self, declaration: str):
        """选择 B站创作声明。"""
        print(f"[Bilibili] 选择创作声明: {declaration}")

        result = self.cdp.evaluate(f"""
            (async () => {{
                const targetDeclaration = {json.dumps(declaration, ensure_ascii=False)};
                const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                const visible = (el) => {{
                    if (!el) return false;
                    const style = getComputedStyle(el);
                    const rect = el.getBoundingClientRect();
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && rect.width > 0
                        && rect.height > 0;
                }};
                const clickLikeUser = (el) => {{
                    const rect = el.getBoundingClientRect();
                    const options = {{
                        bubbles: true,
                        cancelable: true,
                        clientX: rect.x + rect.width / 2,
                        clientY: rect.y + rect.height / 2,
                        view: window,
                    }};
                    for (const type of ['pointerover', 'mouseover', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {{
                        el.dispatchEvent(new MouseEvent(type, options));
                    }}
                }};
                const readSelected = () => {{
                    const input = document.querySelector('.creation-statement-container input');
                    return clean(input?.value || input?.getAttribute('value') || '');
                }};
                const readSelectedOption = () => clean(
                    Array.from(document.querySelectorAll('.creation-statement-container .bcc-option.selected'))
                        .filter(visible)
                        .map((el) => el.innerText || el.textContent)
                        .find(Boolean) || ''
                );

                const current = readSelected() || readSelectedOption();
                if (current === targetDeclaration) {{
                    return {{ ok: true, selected: current, changed: false }};
                }}

                const field = document.querySelector(
                    '.creation-statement-container .bcc-select-input-wrap, '
                    + '.creation-statement-container input, '
                    + '.creation-statement-container .bcc-select'
                );
                if (!field) {{
                    return {{ ok: false, reason: 'declaration selector not found' }};
                }}
                field.scrollIntoView({{ block: 'center', inline: 'nearest' }});
                clickLikeUser(field);
                await new Promise((resolve) => setTimeout(resolve, 350));

                const item = Array.from(document.querySelectorAll('.creation-statement-container .bcc-option'))
                    .find((el) => clean(el.innerText || el.textContent) === targetDeclaration);
                if (!item) {{
                    return {{
                        ok: false,
                        reason: 'declaration item not found',
                        available: Array.from(document.querySelectorAll('.creation-statement-container .bcc-option'))
                            .map((el) => clean(el.innerText || el.textContent))
                            .filter(Boolean),
                    }};
                }}

                item.scrollIntoView({{ block: 'center', inline: 'nearest' }});
                clickLikeUser(item);
                item.click();
                const span = item.querySelector('span');
                if (span) {{
                    clickLikeUser(span);
                    span.click();
                }}

                const input = document.querySelector('.creation-statement-container input');
                        if (input) {{
                            input.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            input.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        }}

                await new Promise((resolve) => setTimeout(resolve, 500));
                const selected = readSelected() || readSelectedOption();
                return {{
                    ok: selected === targetDeclaration,
                    selected,
                    changed: true,
                }};
            }})()
        """) or {{}}

        if not result.get("ok"):
            raise CDPError(f"未能选择 B站创作声明 {declaration}: {result}")

        print(f"[Bilibili] 创作声明已设置为: {result.get('selected') or declaration}")
        self.cdp.sleep(ACTION_INTERVAL)

    def _select_category(self, category: str):
        """选择 B站分区。"""
        print(f"[Bilibili] 选择分区: {category}")

        def read_selected() -> str:
            return self.cdp.evaluate("""
                (() => {
                    const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                    return clean(
                        document.querySelector('.video-human-type .select-controller .select-item-cont-inserted')?.innerText
                        || document.querySelector('.video-human-type .select-controller')?.innerText
                        || ''
                    );
                })()
            """) or ""

        selected_now = read_selected()
        if selected_now == category:
            result = {"ok": True, "selected": category, "changed": False}
        else:
            list_info = self.cdp.evaluate("""
                (() => {
                    const visible = (el) => {
                        if (!el) return false;
                        const style = getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none'
                            && style.visibility !== 'hidden'
                            && Number(style.opacity || '1') !== 0
                            && rect.width > 0
                            && rect.height > 0;
                    };
                    const list = Array.from(document.querySelectorAll('.drop-list-v2-container.human-type-list'))
                        .find(visible);
                    return list ? { ok: true } : null;
                })()
            """)

            if not list_info:
                trigger_rect = self.cdp.evaluate("""
                    (() => {
                        const current = document.querySelector(
                            '.video-human-type .select-controller, .video-human-type .selector-container'
                        );
                        if (!current) return { ok: false, reason: 'category selector not found' };
                        current.scrollIntoView({ block: 'center', inline: 'nearest' });
                        const rect = current.getBoundingClientRect();
                        return {
                            ok: true,
                            x: rect.left + rect.width / 2,
                            y: rect.top + rect.height / 2,
                        };
                    })()
                """) or {}
                if not trigger_rect.get("ok"):
                    result = trigger_rect
                else:
                    self.ui.move_mouse(trigger_rect["x"], trigger_rect["y"])
                    self.cdp.sleep(0.15)
                    self.ui.click_mouse(trigger_rect["x"], trigger_rect["y"])

                    result = None
                    for _ in range(12):
                        self.cdp.sleep(0.25, minimum_seconds=0.15)
                        list_info = self.cdp.evaluate("""
                            (() => {
                                const visible = (el) => {
                                    if (!el) return false;
                                    const style = getComputedStyle(el);
                                    const rect = el.getBoundingClientRect();
                                    return style.display !== 'none'
                                        && style.visibility !== 'hidden'
                                        && Number(style.opacity || '1') !== 0
                                        && rect.width > 0
                                        && rect.height > 0;
                                };
                                const list = Array.from(document.querySelectorAll('.drop-list-v2-container.human-type-list'))
                                    .find(visible);
                                return list ? { ok: true } : null;
                            })()
                        """)
                        if list_info:
                            break
                    if not list_info:
                        result = {"ok": False, "reason": "category dropdown not opened"}
            else:
                result = None

            if result is None:
                item_rect = self.cdp.evaluate(f"""
                    (async () => {{
                        const targetCategory = {json.dumps(category, ensure_ascii=False)};
                        const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                        const visible = (el) => {{
                            if (!el) return false;
                            const style = getComputedStyle(el);
                            const rect = el.getBoundingClientRect();
                            return style.display !== 'none'
                                && style.visibility !== 'hidden'
                                && Number(style.opacity || '1') !== 0
                                && rect.width > 0
                                && rect.height > 0;
                        }};
                        const list = Array.from(document.querySelectorAll('.drop-list-v2-container.human-type-list'))
                            .find(visible);
                        if (!list) return {{ ok: false, reason: 'category dropdown not opened' }};
                        const item = Array.from(list.querySelectorAll('.drop-list-v2-item'))
                            .find((el) => clean(el.innerText || el.textContent) === targetCategory);
                        if (!item) {{
                            return {{
                                ok: false,
                                reason: 'category item not found',
                                available: clean(list.innerText || list.textContent),
                            }};
                        }}
                        const wrapper = item.closest('.drop-list-v2-content-wrp') || list;
                        let offsetTop = item.offsetTop;
                        for (let parent = item.offsetParent; parent && parent !== wrapper; parent = parent.offsetParent) {{
                            offsetTop += parent.offsetTop || 0;
                        }}
                        wrapper.scrollTop = Math.max(0, offsetTop - wrapper.clientHeight / 2 + item.clientHeight / 2);
                        item.scrollIntoView({{ block: 'nearest', inline: 'nearest' }});
                        await new Promise((resolve) => setTimeout(resolve, 100));
                        const itemBox = item.getBoundingClientRect();
                        const wrapperBox = wrapper.getBoundingClientRect();
                        const x = Math.max(wrapperBox.left + 2, Math.min(itemBox.left + itemBox.width / 2, wrapperBox.right - 2));
                        const y = Math.max(wrapperBox.top + 2, Math.min(itemBox.top + itemBox.height / 2, wrapperBox.bottom - 2));
                        if (
                            itemBox.bottom < wrapperBox.top
                            || itemBox.top > wrapperBox.bottom
                            || itemBox.right < wrapperBox.left
                            || itemBox.left > wrapperBox.right
                        ) {{
                            return {{
                                ok: false,
                                reason: 'category item is outside dropdown viewport after scroll',
                                itemRect: {{
                                    top: Math.round(itemBox.top),
                                    bottom: Math.round(itemBox.bottom),
                                    left: Math.round(itemBox.left),
                                    right: Math.round(itemBox.right),
                                }},
                                wrapperRect: {{
                                    top: Math.round(wrapperBox.top),
                                    bottom: Math.round(wrapperBox.bottom),
                                    left: Math.round(wrapperBox.left),
                                    right: Math.round(wrapperBox.right),
                                }},
                            }};
                        }}
                        return {{ ok: true, x, y }};
                    }})()
                """) or {}

                if not item_rect.get("ok"):
                    result = item_rect
                else:
                    self.ui.move_mouse(item_rect["x"], item_rect["y"])
                    self.cdp.sleep(0.15)
                    self.ui.click_mouse(item_rect["x"], item_rect["y"])
                    self.cdp.sleep(0.5)
                    selected = read_selected()
                    result = {
                        "ok": selected == category,
                        "selected": selected,
                        "changed": True,
                    }

        if not result.get("ok"):
            raise CDPError(f"未能选择 B站分区 {category}: {result}")

        print(f"[Bilibili] 分区已设置为: {result.get('selected') or category}")
        self.cdp.sleep(ACTION_INTERVAL)

    def _upload_cover(self, cover_path: str):
        """把同一张横版封面分别上传到首页推荐和个人空间。"""
        print(f"[Bilibili] 上传封面: {cover_path}")

        opened = self.cdp.evaluate(r"""
            (() => {
                const fallbackCandidates = Array.from(document.querySelectorAll(
                    'span.edit-text, .cover-img span, .cover-main span, '
                    + '.cover-item span, [class*="cover"] span, [class*="cover"] button'
                ));
                const target = document.querySelector('.cover-empty-pill')
                    || fallbackCandidates.find((el) =>
                        ['添加主封面', '封面设置'].some((text) =>
                            (el.textContent || '').trim().includes(text)
                        )
                    );
                if (!target) return false;
                target.scrollIntoView({ block: 'center' });
                const r = target.getBoundingClientRect();
                const options = {
                    bubbles: true,
                    cancelable: true,
                    clientX: r.x + r.width / 2,
                    clientY: r.y + r.height / 2,
                    view: window,
                };
                for (const type of ['pointerover', 'mouseover', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                    target.dispatchEvent(new MouseEvent(type, options));
                }
                return true;
            })()
        """)

        if not opened:
            raise CDPError("未找到 B站添加主封面入口")

        self.cdp.sleep(1.2)

        initial = self._read_cover_editor_state()
        panel_labels = (("4_3", "首页推荐封面"), ("16_9", "个人空间封面"))
        if not initial.get("editorOpen") or not all(
            initial.get("panels", {}).get(ratio, {}).get("fingerprint")
            and initial["panels"][ratio].get("opaquePixels", 0) > 0
            and label in initial["panels"][ratio].get("title", "")
            for ratio, label in panel_labels
        ):
            raise CDPError("B站封面编辑器缺少首页推荐或个人空间画面")

        for ratio, label in (("4_3", "首页推荐"), ("16_9", "个人空间")):
            before_upload = self._select_cover_panel(ratio, label)
            self._upload_cover_file(cover_path)
            for _ in range(20):
                state = self._read_cover_editor_state()
                panel = state.get("panels", {}).get(ratio, {})
                if panel.get("active") and panel.get("fingerprint") != before_upload and panel.get("opaquePixels", 0) > 0:
                    break
                self.cdp.sleep(0.5)
            else:
                raise CDPError(f"B站{label}封面上传后画面未更新，已停止投稿")

        final = self._read_cover_editor_state()
        for ratio, label in (("4_3", "首页推荐"), ("16_9", "个人空间")):
            panel = final.get("panels", {}).get(ratio, {})
            if panel.get("fingerprint") == initial["panels"][ratio]["fingerprint"] or panel.get("opaquePixels", 0) <= 0:
                raise CDPError(f"B站{label}封面未保留上传结果，已停止投稿")

        self._complete_cover_editor()
        print("[Bilibili] 首页推荐 4:3 与个人空间 16:9 封面均已上传")

    def _read_cover_editor_state(self) -> dict[str, Any]:
        """读取两个画布的选中状态和可见内容指纹。"""
        return self.cdp.evaluate(r"""
            (() => {
                const editor = document.querySelector('.cover-editor');
                const panels = {};
                for (const ratio of ['4_3', '16_9']) {
                    const image = editor?.querySelector('#editor_' + ratio);
                    const panel = image?.parentElement;
                    const canvas = image?.querySelector('canvas.lower-canvas');
                    const title = panel?.querySelector('.cover-editor-panel-canvas-title .text')?.textContent || '';
                    let fingerprint = null;
                    let opaquePixels = 0;
                    if (canvas) {
                        try {
                            const { width, height } = canvas;
                            const pixels = canvas.getContext('2d').getImageData(0, 0, width, height).data;
                            let hash = 2166136261;
                            for (let y = 0; y < height; y += 20) {
                                for (let x = 0; x < width; x += 20) {
                                    const offset = (y * width + x) * 4;
                                    if (pixels[offset + 3] > 0) opaquePixels++;
                                    for (let channel = 0; channel < 4; channel++) {
                                        hash = Math.imul(hash ^ pixels[offset + channel], 16777619);
                                    }
                                }
                            }
                            fingerprint = (hash >>> 0).toString(16);
                        } catch (_) {}
                    }
                    panels[ratio] = {
                        active: Boolean(panel?.classList.contains('active')),
                        fingerprint,
                        opaquePixels,
                        title: title.trim(),
                    };
                }
                return { editorOpen: Boolean(editor), panels };
            })()
        """) or {}

    def _select_cover_panel(self, ratio: str, label: str) -> str:
        """点击对应画面，而不是只改标题或复用当前选中区。"""
        selected = self.cdp.evaluate(f"""
            (() => {{
                const image = document.querySelector('.cover-editor #editor_{ratio}');
                if (!image) return null;
                image.scrollIntoView({{ block: 'center' }});
                const rect = image.getBoundingClientRect();
                return {{ x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 }};
            }})()
        """)
        if not selected:
            raise CDPError(f"未找到 B站{label}封面画面")
        self.ui.click_mouse(selected["x"], selected["y"])
        self.cdp.sleep(0.3)
        state = self._read_cover_editor_state()
        panel = state.get("panels", {}).get(ratio, {})
        if not panel.get("active") or not panel.get("fingerprint"):
            raise CDPError(f"B站{label}封面画面未选中")
        return str(panel["fingerprint"])

    def _upload_cover_file(self, cover_path: str):
        """使用左下角共用上传入口，把文件送入当前选中的画面。"""

        document = self.cdp.send("DOM.getDocument")
        root_id = document.get("root", {}).get("nodeId")
        if not root_id:
            raise CDPError("未能读取 B站封面编辑器 DOM")

        query = self.cdp.send("DOM.querySelector", {
            "nodeId": root_id,
            "selector": '.cover-editor .bcc-upload-wrapper input[type="file"][accept*="image"]',
        })
        node_id = query.get("nodeId")
        if not node_id:
            raise CDPError("未找到 B站封面编辑器图片上传输入框")

        self.cdp.send("DOM.setFileInputFiles", {
            "files": [cover_path],
            "nodeId": node_id,
        })
        self._dispatch_cover_input_events()

    def _complete_cover_editor(self):
        """两个画面都验证后再保存编辑器。"""
        completed = self.cdp.evaluate(r"""
            (() => {
                const candidates = Array.from(document.querySelectorAll(
                    '.cover-editor .submit, .cover-editor button, .cover-editor div'
                ));
                const target = candidates.find((el) => {
                    const text = (el.innerText || el.textContent || '').trim();
                    const r = el.getBoundingClientRect();
                    return ['完成', '确定'].includes(text)
                        && r.width > 0
                        && r.height > 0;
                });
                if (!target) return false;
                const r = target.getBoundingClientRect();
                const options = {
                    bubbles: true,
                    cancelable: true,
                    clientX: r.x + r.width / 2,
                    clientY: r.y + r.height / 2,
                    view: window,
                };
                for (const type of ['pointerover', 'mouseover', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                    target.dispatchEvent(new MouseEvent(type, options));
                }
                return true;
            })()
        """)
        if not completed:
            raise CDPError("未找到 B站封面编辑器完成按钮")

        for _ in range(20):
            if not self.cdp.evaluate("Boolean(document.querySelector('.cover-editor'))"):
                return
            self.cdp.sleep(0.5)
        raise CDPError("B站双封面保存后编辑器未关闭，已停止投稿")

    def _dispatch_cover_input_events(self):
        """补发 B站封面文件输入事件，确保重复选择同一文件也能生效。"""
        result = self.cdp.evaluate(r"""
            (() => {
                const input = document.querySelector(
                    '.cover-editor input[type="file"][accept*="image"]'
                );
                if (!input) return { ok: false };
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.dispatchEvent(new Event('change', { bubbles: true }));
                return { ok: true };
            })()
        """) or {}
        if not result.get("ok"):
            raise CDPError("未能触发 B站封面文件输入事件")

    def _click_publish(self):
        """校验并点击唯一可见、启用的主投稿按钮一次。"""
        print("[Bilibili] 点击发布按钮...")

        result = self._read_publish_button_state(click=True)
        if result.get("status") != "clicked" or not result.get("clicked"):
            reason = result.get("reason") or result.get("status") or "未知原因"
            raise CDPError(f"B站投稿按钮不可点击: {reason}")
        self.cdp.sleep(2)

        print("[Bilibili] 投稿按钮已点击")

    # ========================================================================
    # 平台信息
    # ========================================================================

    @property
    def platform_name(self) -> str:
        """平台名称"""
        return "bilibili"

    @property
    def platform_display_name(self) -> str:
        """平台显示名称"""
        return "B站"

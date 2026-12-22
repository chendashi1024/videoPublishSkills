"""主号发布的会话绑定。授权、成片指纹和跨进程防重由 OPC 真源判定。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from core.cdp_client import CDPError
from publish_browser_guard import validate_publish_browser

if sys.platform == "darwin":
    import pwd

    ROOT = Path(pwd.getpwuid(os.getuid()).pw_dir) / "Documents/cge-opc"
else:
    ROOT = Path.home() / "Documents/cge-opc"
PLATFORMS = {"bilibili", "kuaishou"}


class PublishBlocked(CDPError):
    """未能取得本次实际操作的完整凭据。"""


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise PublishBlocked(f"OPC_PUBLISH_BLOCKED：{reason}")


def is_episode_path(value: str | None) -> bool:
    """同时识别词法路径、软链目标及独立工作树中的主号目录。"""
    if not value:
        return False
    path = Path(value).absolute()
    for candidate in (path, path.resolve()):
        if candidate.is_relative_to(ROOT / "视频"):
            return True
        for parent in candidate.parents:
            if parent.name == "视频" and parent.parent.name == "cge-opc":
                return True
            if (parent / "脚本/episode-state.json").is_file():
                return True
    return False


def reject_episode_files(files: list[str | None]) -> None:
    _require(not any(map(is_episode_path, files)), "主号素材须由主发布流程校验")


def check_legacy_cli(parser: Any, args: Any) -> None:
    if args.command in {"fill", "publish"}:
        try:
            reject_episode_files(
                [args.video, getattr(args, "title_file", None), args.content_file, *(args.images or [])]
            )
        except PublishBlocked as error:
            parser.error(str(error))


def _regular(value: str | Path) -> Path:
    path = Path(value).absolute()
    _require(path.is_file() and path == path.resolve(), "文件不存在、路径含软链或未规范化")
    return path


def _copy_input(value: str) -> Path:
    """仅识别 macOS 自带的 /tmp 别名，其余路径分量仍逐一拒绝软链。"""
    path = Path(value).absolute()
    tmp = Path("/tmp")
    if sys.platform == "darwin" and path.is_relative_to(tmp) and tmp.is_symlink():
        _require(
            tmp.lstat().st_uid == 0 and tmp.readlink() == Path("private/tmp"), "系统临时目录别名异常"
        )
        path = Path("/private/tmp") / path.relative_to(tmp)
    return _regular(path)


def _version(path: Path) -> tuple[int, ...]:
    stat = _regular(path).stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def prepare(args: Any, title: str, content: str, body: str, tags: list[str]) -> Attempt | None:
    sources = [
        args.title_file,
        args.content_file,
        args.video,
        args.cover,
        args.cover_horizontal,
        *(args.images or []),
    ]
    dedicated = args.platform in PLATFORMS and (args.port == 9222 or args.account == "edge")
    if not dedicated and not any(map(is_episode_path, sources)):
        return None
    _require(args.platform in PLATFORMS, "本仓不支持该主号平台")
    _require(
        (args.host, args.port, args.account) == ("127.0.0.1", 9222, "edge"), "主号必须显式使用专用 Edge"
    )
    _require(
        bool(args.video and args.cover and not args.cover_horizontal and not args.skip_file_check),
        "需要本地成片和本平台封面",
    )
    video, cover = _regular(args.video), _regular(args.cover)
    root = ROOT / "视频/制作中"
    _require(
        video.is_relative_to(root) and len(video.relative_to(root).parts) >= 2,
        "成片不属于主号制作中目录",
    )
    episode = root / video.relative_to(root).parts[0]
    _require(cover.is_relative_to(episode), "封面不属于本期")
    _regular(episode / "脚本/episode-state.json")
    _regular(ROOT / "skill/video-publish/scripts/publish_guard.py")
    inputs = [
        (_copy_input(path), expected)
        for path, expected in ((args.title_file, title), (args.content_file, content))
        if path
    ]
    for path, _ in inputs:
        _require(not is_episode_path(str(path)) or path.is_relative_to(episode), "标题或正文来自其他期")
    args.video, args.cover = str(video), str(cover)
    return Attempt(
        episode, args.platform, video, cover, title, content, body, tags, inputs, not args.auto_publish
    )


def read_account_id(cdp: Any, platform: str) -> str:
    """只返回当前登录用户 ID，禁止使用作品作者、昵称、登录缓存或传入账号名。"""
    if platform == "kuaishou":
        raise PublishBlocked("OPC_PUBLISH_BLOCKED：缺少已核实的快手当前账号 ID 回读方式")
    _require(platform == "bilibili", "没有匹配的身份适配器")
    value = cdp.evaluate("""
        (async () => {
            if (location.origin !== 'https://member.bilibili.com') return null;
            const r = await fetch('https://api.bilibili.com/x/web-interface/nav', {
                credentials:'include', cache:'no-store', redirect:'error',
                signal:AbortSignal.timeout(8000)
            });
            if (!r.ok) return null;
            const {code, data} = await r.json();
            return code === 0 && data?.isLogin === true &&
                Number.isSafeInteger(data.mid) && data.mid > 0 ? String(data.mid) : null;
        })()
    """)
    _require(
        isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]*", value)),
        "无法回读 B 站当前登录用户 mid",
    )
    return value


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    _require(len(result) == len(pairs), "发布校验响应包含重复字段")
    return result


@dataclass
class Attempt:
    episode: Path
    platform: str
    video: Path
    cover: Path
    title: str
    content: str
    body: str
    tags: list[str]
    inputs: list[tuple[Path, str]]
    preview: bool
    attempt_id: str = field(default_factory=lambda: str(uuid4()), init=False)
    fingerprint: str = field(default="", init=False)
    account: str = field(default="", init=False)
    uploaded: int = field(default=0, init=False)
    filled: bool = field(default=False, init=False)
    consumed: bool = field(default=False, init=False)
    click_pending: bool = field(default=False, init=False)
    click_started: bool = field(default=False, init=False)
    socket: Any = field(default=None, init=False, repr=False)

    @property
    def files(self) -> tuple[Path, ...]:
        # B 站两种比例分别上传同一张横封。
        return (self.video, self.cover) + ((self.cover,) if self.platform == "bilibili" else ())

    def bind(self, publisher: Any) -> None:
        cdp = publisher.cdp
        _require(
            self.socket is None
            and cdp.ws is not None
            and publisher.platform_name == self.platform
            and publisher.account_name == "edge",
            "未连接正确的发布器",
        )
        self.socket = cdp.ws
        cdp.opc_attempt = self

    def _identity(self, cdp: Any) -> str:
        _require(
            self.socket is not None
            and self.socket is cdp.ws
            and (cdp.host, cdp.port) == ("127.0.0.1", 9222),
            "发布会话已更换",
        )
        validate_publish_browser(cdp.host, cdp.port)
        url = urlsplit(cdp.get_current_url())
        from bilibili.config import BILIBILI_CREATOR_URL
        from kuaishou.config import KUAISHOU_CREATOR_URL

        expected = urlsplit(
            BILIBILI_CREATOR_URL if self.platform == "bilibili" else KUAISHOU_CREATOR_URL
        )
        _require(url[:3] == expected[:3], "当前标签页不是目标平台投稿页")
        account = read_account_id(cdp, self.platform)
        _require(bool(account) and (not self.account or self.account == account), "当前账号缺失或已更换")
        return account

    def verify(self, cdp: Any, step: str) -> None:
        """每次写文件和提交前用相同尝试号调用固定真源，不缓存放行结果。"""
        account = self._identity(cdp)
        files = {self.video, self.cover, *(path for path, _ in self.inputs)}
        versions = {path: _version(path) for path in files}
        for path, expected in self.inputs:
            _require(
                _regular(path).read_text(encoding="utf-8").strip() == expected, "标题或正文文件已变更"
            )
        script = _regular(ROOT / "skill/video-publish/scripts/publish_guard.py")
        command = [
            sys.executable,
            str(script),
            "--video-dir",
            str(self.episode),
            "--platform",
            self.platform,
            "--step",
            step,
            "--video",
            str(_regular(self.video)),
            "--cover",
            str(_regular(self.cover)),
        ]
        if self.preview:
            _require(step == "upload", "交接模式不可提交")
            command.append("--preview")
        payload = {
            "title": self.title,
            "content": self.content,
            "attemptId": self.attempt_id,
            "accountId": account,
        }
        try:
            result = subprocess.run(
                command,
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                encoding="utf-8",
                timeout=180,
                check=True,
            )
            _require(len(result.stdout.splitlines()) == 1, "发布校验未返回唯一结果")
            receipt = json.loads(result.stdout, object_pairs_hook=_unique_fields)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise PublishBlocked("OPC_PUBLISH_BLOCKED：发布真源拒绝或不可用，禁止自动重试") from None
        _require(
            isinstance(receipt, dict)
            and receipt.get("ok") is True
            and receipt.get("contentId") == self.episode.name
            and receipt.get("platform") == self.platform,
            "真源回执与本次发布不符",
        )
        digest = receipt.get("deliverySha256")
        _require(
            isinstance(digest, str)
            and bool(re.fullmatch("[0-9a-f]{64}", digest))
            and (not self.fingerprint or digest == self.fingerprint),
            "交付指纹缺失或变化",
        )
        self.account, self.fingerprint = account, digest
        _require(self._identity(cdp) == account, "校验期间账号变化")
        _require(all(_version(path) == stamp for path, stamp in versions.items()), "校验期间文件已变更")

    def upload(self, cdp: Any, files: list[str]) -> None:
        _require(
            self.uploaded < len(self.files) and files == [str(self.files[self.uploaded])],
            "上传文件、顺序或次数错误",
        )
        self.verify(cdp, "upload")
        self.uploaded += 1

    def finish_fill(self, cdp: Any) -> None:
        _require(self.uploaded == len(self.files), "未完成本版成片与封面上传")
        self.read_form(cdp)
        self.filled = True

    def read_form(self, cdp: Any) -> None:
        """按填表使用的选择器回读当前唯一标题、正文和话题。"""
        from bilibili.config import SELECTORS as bili
        from kuaishou.config import SELECTORS as ks

        is_bili = self.platform == "bilibili"
        selectors = bili if is_bili else ks
        form = cdp.evaluate(f"""
            (() => {{
                const read = selector => {{
                    const nodes = [...document.querySelectorAll(selector)]
                        .filter(el => el.getClientRects().length);
                    return nodes.length === 1 ? nodes[0].value ?? nodes[0].innerText : null;
                }};
                const bili = {json.dumps(is_bili)};
                const tags = bili ? '#tag-container .label-item-v2-container'
                    : '#work-description-edit .at-tag-item, div[contenteditable=true][class*=description] .at-tag-item';
                return {{
                    title: bili ? read({json.dumps(selectors["title_input"])}) : '',
                    body: read({json.dumps(selectors["content_input"])}),
                    tags: [...document.querySelectorAll(tags)].map(el =>
                        (el.getAttribute('data-tag-name') || el.innerText).trim().replace(/^#/, ''))
                }};
            }})()
        """)
        expected = (
            self.body
            if is_bili
            else " ".join(
                [self.title, self.body if self.body.strip() != self.title.strip() else "", *self.tags]
            )
        )
        _require(
            isinstance(form, dict)
            and form.get("title") == (self.title if is_bili else "")
            and isinstance(form.get("body"), str)
            and form["body"].split() == expected.split()
            and form.get("tags") == [t.lstrip("#") for t in self.tags],
            "投稿页标题、正文或话题与本期不一致",
        )

    def submit(self, cdp: Any) -> None:
        _require(self.filled and not self.preview and not self.consumed, "未完成填稿、交接或重复提交")
        self.read_form(cdp)
        self.consumed = True
        self.verify(cdp, "submit")
        self.read_form(cdp)
        self.click_pending = True


def bound(publisher: Any) -> Attempt | None:
    """专用端点的快手、B站操作必须绑定到本次流水线，不接受裸点击。"""
    cdp = getattr(publisher, "cdp", None)
    attempt = getattr(cdp, "opc_attempt", None)
    if isinstance(attempt, Attempt):
        _require(
            attempt.platform == publisher.platform_name and publisher.account_name == "edge",
            "发布器与会话不一致",
        )
        return attempt
    if getattr(publisher, "platform_name", None) in PLATFORMS:
        _require(
            getattr(publisher, "port", None) != 9222
            and getattr(cdp, "port", None) != 9222
            and getattr(publisher, "account_name", None) != "edge",
            "专用发布器未绑定校验",
        )
    return None


def check_fill(
    publisher: Any, title: str, content: str, video: str, cover: str | None, auto_publish: bool
) -> None:
    attempt = bound(publisher)
    if not attempt:
        reject_episode_files([video, cover])
        return
    _require(
        not auto_publish
        and not attempt.uploaded
        and (title, content, video, cover)
        == (attempt.title, attempt.body, str(attempt.video), str(attempt.cover)),
        "填稿参数不匹配或试图绕过统一提交",
    )


def before_submit(publisher: Any) -> None:
    attempt = bound(publisher)
    if attempt:
        _require(
            attempt.click_pending and attempt.socket is publisher.cdp.ws, "只能在最终校验后点击一次"
        )
        attempt.click_pending = False
        attempt.click_started = True


def before_file_input(cdp: Any, files: list[str]) -> None:
    attempt = getattr(cdp, "opc_attempt", None)
    if isinstance(attempt, Attempt):
        attempt.upload(cdp, files)
        return
    reject_episode_files(files)
    if cdp.port == 9222:
        # 旧发布器和通用 CDP 不得借用主号投稿页。
        url = (
            cdp.get_current_url() if hasattr(cdp, "get_current_url") else cdp._evaluate("location.href")
        )
        _require(
            urlsplit(url).hostname in {"creator.xiaohongshu.com", "creator.douyin.com"},
            "专用端点上传缺少本期校验",
        )

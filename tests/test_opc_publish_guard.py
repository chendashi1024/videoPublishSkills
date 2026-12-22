"""在隔离目录跑真实发布入口、文件写入和最终点击逻辑，所有外部会话由夹具代替。"""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import cdp_publish
import cdp_publish_new
import opc_publish_guard as guard
import publish_pipeline as pipeline
from bilibili.config import BILIBILI_CREATOR_URL
from bilibili.publisher_core import BilibiliPublisherCore
from core.cdp_client import CDPClient
from kuaishou.config import KUAISHOU_CREATOR_URL
from kuaishou.publisher_core import KuaishouPublisherCore

# 只模拟跨仓接口和拒绝语义，不验证上游真实授权实现。
FIXTURE_GUARD = """
import hashlib, json, sys
from pathlib import Path
def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1]
root = Path(arg('--video-dir'))
stage = arg('--step')
platform = arg('--platform')
data = json.load(sys.stdin)
preview = '--preview' in sys.argv
log = root / 'checks'
with log.open('a') as f:
    print(json.dumps([stage, data, preview]), file=f)
state = (root / '脚本/episode-state.json').read_text()
if state in ('expired', 'published', 'no_authorization', 'out_of_scope', 'unknown'):
    sys.exit(2)
if data['accountId'] != '12345' or data['title'] != '标题' or data['content'] != '正文\\n#主题':
    sys.exit(2)
digest = hashlib.sha256(Path(arg('--video')).read_bytes()+Path(arg('--cover')).read_bytes()).hexdigest()
result = dict(ok=True, contentId=root.name, platform=platform, deliverySha256=digest)
if state == 'malformed':
    print('bad')
elif state == 'partial':
    print('{"ok":true}')
elif state == 'wrong_platform':
    result['platform'] = 'wrong'
elif state == 'wrong_episode':
    result['contentId'] = 'wrong'
elif state == 'truthy':
    result['ok'] = 1
elif state == 'duplicate':
    print('{"ok":false,'+json.dumps(result)[1:])
    sys.exit()
if state != 'partial':
    print(json.dumps(result))
"""


class Socket:
    def __init__(self):
        self.uploads = []
        self.clicks = 0

    def send(self, data):
        command = json.loads(data)
        self.command_id = command["id"]
        assert command["method"] == "DOM.setFileInputFiles"
        self.uploads.extend(command["params"]["files"])

    def recv(self):
        return json.dumps({"id": self.command_id, "result": {}})

    def close(self):
        pass


class Scenario:
    def __init__(self, root, monkeypatch, platform="bilibili"):
        monkeypatch.setattr(guard, "ROOT", root)
        self.episode = root / "视频/制作中/示例"
        self.state = self.episode / "脚本/episode-state.json"
        self.state.parent.mkdir(parents=True)
        self.state.write_text("ready")
        self.script = root / "skill/video-publish/scripts/publish_guard.py"
        self.script.parent.mkdir(parents=True)
        self.script.write_text(FIXTURE_GUARD)
        self.video = self.episode / "成片.mp4"
        self.cover = self.episode / "封面.png"
        self.video.write_bytes(b"video")
        self.cover.write_bytes(b"cover")
        self.account = "12345"
        self.body = "正文"
        self.args = [
            "publish_pipeline",
            "--account",
            "edge",
            "--platform",
            platform,
            "--title",
            "标题",
            "--content",
            "正文\n#主题",
            "--video",
            str(self.video),
            "--cover",
            str(self.cover),
            "--auto-publish",
        ]
        self.mock_browser(monkeypatch, platform)

    def mock_browser(self, monkeypatch, platform, *, use_platform_controls=False):
        monkeypatch.setattr(sys, "argv", self.args)
        self.ensure = Mock(return_value=True)
        monkeypatch.setattr(pipeline, "ensure_chrome", self.ensure)
        monkeypatch.setattr(guard, "validate_publish_browser", Mock())
        monkeypatch.setattr(pipeline, "_select_bilibili_tags", Mock())
        monkeypatch.setattr(pipeline, "_select_kuaishou_topics", Mock())
        self.socket = Socket()
        self.wait = Mock()
        self.connected = Mock()
        self.after_video = Mock()
        self.platform = platform
        cls = BilibiliPublisherCore if platform == "bilibili" else KuaishouPublisherCore
        self.publisher = cls(account_name="edge")
        cdp = self.publisher.cdp
        self.cdp = cdp
        url = BILIBILI_CREATOR_URL if platform == "bilibili" else KUAISHOU_CREATOR_URL

        def connect(**kwargs):
            self.connected(**kwargs)
            assert kwargs["default_url"] == url
            cdp.ws = self.socket

        def upload_cover(path):
            self.after_video()
            for _ in range(2 if platform == "bilibili" else 1):
                cdp.send("DOM.setFileInputFiles", {"files": [path], "nodeId": 2})

        monkeypatch.setattr(cdp, "connect", connect)
        monkeypatch.setattr(cdp, "get_current_url", lambda: url)
        monkeypatch.setattr(cdp, "sleep", Mock())
        monkeypatch.setattr(cdp, "evaluate", self.evaluate)
        monkeypatch.setattr(self.publisher.ui, "find_element", Mock(return_value={"nodeId": 1}))
        for name in (
            "_fill_title",
            "_fill_content",
            "_select_declaration",
            "_select_category",
            "_dispatch_file_input_events",
            "_wait_for_upload_form",
        ):
            if hasattr(self.publisher, name):
                monkeypatch.setattr(self.publisher, name, Mock())
        monkeypatch.setattr(self.publisher, "check_login", lambda: True)
        if not use_platform_controls:
            monkeypatch.setattr(self.publisher, "_upload_cover", upload_cover)
            monkeypatch.setattr(self.publisher, "_wait_video_processing", self.wait)
        monkeypatch.setattr(sys.modules[cls.__module__], cls.__name__, lambda **kw: self.publisher)

    def evaluate(self, expression):
        if "/x/web-interface/nav" in expression:
            return self.account
        if "batchMode" in expression:
            return {"count": 0, "batchMode": False}
        if "const read = selector" in expression:
            if self.platform == "bilibili":
                return {"title": "标题", "body": self.body, "tags": ["主题"]}
            return {"title": "", "body": "标题\n正文 #主题", "tags": ["主题"]}
        if "control.click()" in expression or "target.dispatchEvent" in expression:
            self.socket.clicks += 1
            return {"status": "clicked", "clicked": True, "ok": True}
        if "terminalTexts" in expression:
            return {"published": True, "text": "发布成功"}
        raise AssertionError("夹具未预期的脚本")

    def checks(self):
        log = self.episode / "checks"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def blocked(self, uploads=0):
        with pytest.raises(SystemExit) as failure:
            pipeline.main()
        assert failure.value.code == 2
        assert self.socket.clicks == 0
        assert len(self.socket.uploads) == uploads


@pytest.fixture
def case(tmp_path, monkeypatch):
    return Scenario(tmp_path.resolve(), monkeypatch)


@pytest.mark.parametrize("platform", ["bilibili", "kuaishou"])
def test_full_pipeline_contract(tmp_path, monkeypatch, capsys, platform):
    run = Scenario(tmp_path.resolve(), monkeypatch, platform)
    if platform == "kuaishou":
        # 只验证拿到可信 ID 后的共用合同，不假设快手已有可用身份接口。
        monkeypatch.setattr(guard, "read_account_id", lambda *_: run.account)
    pipeline.main()
    assert run.socket.uploads == [str(run.video)] + [str(run.cover)] * (
        2 if platform == "bilibili" else 1
    )
    assert run.socket.clicks == 1
    calls = run.checks()
    assert [stage for stage, _, _ in calls] == ["upload"] * len(run.socket.uploads) + ["submit"]
    assert all(not preview for _, _, preview in calls)
    ids = {UUID(data["attemptId"]) for _, data, _ in calls}
    assert len(ids) == 1 and ids.pop().version == 4
    assert run.state.read_text() == "ready"
    output = capsys.readouterr().out
    assert "CLICKED_AWAITING_TERMINAL_CHECK" in output
    assert "PUBLISHED" not in output and "12345" not in output
    with pytest.raises(guard.PublishBlocked):
        pipeline.execute_direct_publish(run.publisher, is_video_mode=True)
    assert run.socket.clicks == 1


@pytest.mark.parametrize(
    "problem",
    [
        "expired",
        "published",
        "no_authorization",
        "out_of_scope",
        "unknown",
        "partial",
        "wrong_platform",
        "wrong_episode",
        "truthy",
        "malformed",
        "duplicate",
    ],
)
def test_rejected_or_invalid_receipt_never_uploads(case, problem):
    case.state.write_text(problem)
    case.blocked()
    assert len(case.checks()) == 1


@pytest.mark.parametrize("account", [None, "", True, "other", "54321"])
def test_missing_or_wrong_account(case, account):
    case.account = account
    case.blocked()


def test_unverified_kuaishou_source_blocks_before_upload(tmp_path, monkeypatch, capsys):
    run = Scenario(tmp_path.resolve(), monkeypatch, "kuaishou")
    run.blocked()
    assert "快手当前账号 ID" in capsys.readouterr().err
    assert not run.checks()


@pytest.mark.parametrize(
    "change", ["account", "cover", "video", "preview", "episode", "port", "script", "link", "scope"]
)
def test_no_fallback_before_browser(case, change):
    if change == "account":
        case.args[2] = "default"
    elif change == "cover":
        del case.args[-3:-1]
    elif change == "video":
        case.args[case.args.index("--video")] = "--video-url"
    elif change == "preview":
        case.args.append("--preview")
    elif change == "episode":
        case.state.unlink()
    elif change == "port":
        case.args += ["--port", "9223"]
    elif change == "script":
        case.script.unlink()
    elif change == "scope":
        case.args[4] = "douyin"
    elif change == "link":
        alias = case.episode.parent.parent / "alias.mp4"
        alias.symlink_to(case.video)
        case.args[case.args.index("--video") + 1] = str(alias)
    case.blocked()
    case.ensure.assert_not_called()
    case.connected.assert_not_called()


@pytest.mark.parametrize(
    "change", ["cover", "video", "account", "expired", "draft", "connection", "text"]
)
def test_changes_during_processing_stop_submit(case, change):
    def alter():
        if change in {"cover", "video"}:
            getattr(case, change).write_bytes(b"new")
        elif change == "account":
            case.account = "56789"
        elif change == "connection":
            case.cdp.ws = Socket()
        elif change == "draft":
            case.body = "别的草稿"
        elif change == "text":
            text.write_text("改过的稿件")
        else:
            case.state.write_text(change)

    text = case.episode / "正文.txt"
    text.write_text("正文\n#主题")
    case.args[7:9] = ["--content-file", str(text)]
    case.wait.side_effect = alter
    case.blocked(3)
    case.wait.assert_called_once()


def test_change_before_cover_stops_second_write(case):
    case.after_video.side_effect = lambda: case.cover.write_bytes(b"other")
    case.blocked(1)


def test_handoff_is_upload_only(case):
    case.args[-1] = "--preview"
    pipeline.main()
    assert case.checks() and all(step == "upload" and preview for step, _, preview in case.checks())
    case.wait.assert_not_called()
    with pytest.raises(guard.PublishBlocked):
        pipeline.execute_direct_publish(case.publisher, is_video_mode=True)
    assert case.socket.clicks == 0


def test_unbound_bypass_paths(case):
    p = case.publisher
    case.cdp.ws = case.socket
    for operation in (
        lambda: p.publish_video("标题", "正文", str(case.video), str(case.cover)),
        lambda: case.cdp.send("DOM.setFileInputFiles", {"files": [str(case.cover)]}),
        lambda: p._read_publish_button_state(click=True),
        p._click_publish,
        lambda: pipeline.execute_direct_publish(p, is_video_mode=True),
    ):
        with pytest.raises(guard.PublishBlocked):
            operation()
    assert case.socket.clicks == 0 and not case.socket.uploads


@pytest.mark.parametrize("entry", [cdp_publish, cdp_publish_new])
def test_legacy_never_opens_opc_media(case, entry, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cli",
            "--port",
            "9224",
            "publish",
            "--title",
            "标题",
            "--content",
            "正文",
            "--video",
            str(case.video),
        ],
    )
    with pytest.raises(SystemExit) as failure:
        entry.main()
    assert failure.value.code == 2


def test_other_business_without_guard(tmp_path):
    cdp = CDPClient(port=9224)
    cdp.ws = Socket()
    other = str(tmp_path / "other.mp4")
    cdp.send("DOM.setFileInputFiles", {"files": [other]})
    assert cdp.ws.uploads == [other]


@pytest.mark.parametrize(
    "login,mid,allowed",
    [(True, 12345, True), (False, 12345, False), (True, 0, False), (True, "12345", False)],
)
def test_bili_identity_javascript_without_network(login, mid, allowed):
    class Offline:
        @staticmethod
        def evaluate(expression):
            # 用本地函数替换请求，仅验证实际注入的脚本，不联网。
            code = (
                """
                const location = {origin: "https://member.bilibili.com"};
                const fetch = async (url, options) => {
                    if (url !== "https://api.bilibili.com/x/web-interface/nav" ||
                        options.cache !== "no-store" || options.credentials !== "include")
                        throw Error("回读必须使用本会话");
                    return {ok:true, json:async()=>JSON.parse(process.argv[1])};
                };
                Promise.resolve("""
                + expression
                + """).then(x=>console.log(JSON.stringify(x)));
            """
            )
            response = {"code": 0, "data": {"isLogin": login, "mid": mid}}
            return json.loads(subprocess.check_output(["node", "-e", code, json.dumps(response)]))

    if allowed:
        assert guard.read_account_id(Offline(), "bilibili") == "12345"
    else:
        with pytest.raises(guard.PublishBlocked):
            guard.read_account_id(Offline(), "bilibili")


def test_change_during_guard_blocks_current_file(case, monkeypatch):
    def read(cdp, platform):
        if case.checks():
            case.video.write_bytes(b"changed while verifying")
        return case.account

    monkeypatch.setattr(guard, "read_account_id", read)
    case.blocked()


def test_lost_response_after_click_is_not_retried(case, monkeypatch, capsys):
    def lost_response(expression):
        result = case.evaluate(expression)
        if case.socket.clicks:
            raise ConnectionError("模拟断线")
        return result

    monkeypatch.setattr(case.cdp, "evaluate", lost_response)
    with pytest.raises(SystemExit):
        pipeline.main()
    assert case.socket.clicks == 1
    assert "PUBLISH_OUTCOME_UNKNOWN" in capsys.readouterr().out
    with pytest.raises(guard.PublishBlocked):
        case.publisher._click_publish()
    assert case.socket.clicks == 1


def test_rejection_before_click_is_not_an_unknown_submission(case, capsys):
    case.wait.side_effect = lambda: case.state.write_text("expired")
    case.blocked(3)
    output = capsys.readouterr().out
    assert "BLOCKED_BEFORE_CLICK" in output and "PUBLISH_OUTCOME_UNKNOWN" not in output


def test_missing_cover_write_never_reaches_submit(case, monkeypatch):
    monkeypatch.setattr(case.publisher, "_upload_cover", Mock())
    case.blocked(1)
    case.wait.assert_not_called()


def test_different_tab_is_rejected(case, monkeypatch):
    monkeypatch.setattr(case.cdp, "get_current_url", lambda: BILIBILI_CREATOR_URL + "-other")
    case.blocked()
    assert not case.checks()


@pytest.mark.parametrize("name,port", [("ordinary", 9224), ("edge-solo", 9223)])
def test_ordinary_cli_still_fills_on_non_reserved_endpoint(case, name, port):
    case.args[2] = name
    case.args += ["--port", str(port)]
    case.args.remove("--auto-publish")
    for option in ("--video", "--cover"):
        other = guard.ROOT / Path(case.args[case.args.index(option) + 1]).name
        other.write_bytes(b"other")
        case.args[case.args.index(option) + 1] = str(other)
    case.publisher.account_name = name
    case.cdp.port = case.publisher.port = port
    pipeline.main()
    assert len(case.socket.uploads) == 3 and not case.socket.clicks and not case.checks()


def test_real_form_readback_detects_edited_draft(case):
    from xhs_dom import DomCDP

    dom = DomCDP(
        '<input placeholder="标题" value="标题"><textarea placeholder="简介">正文</textarea>'
        '<div id="tag-container"><span class="label-item-v2-container">主题</span></div>',
        "window.HTMLElement.prototype.getClientRects = function(){return [this.getBoundingClientRect()]};",
    )
    try:
        attempt = guard.Attempt(
            case.episode,
            "bilibili",
            case.video,
            case.cover,
            "标题",
            "正文\n#主题",
            "正文",
            ["#主题"],
            [],
            False,
        )
        attempt.read_form(dom)
        dom.evaluate("document.querySelector('textarea').value = '另一期'")
        with pytest.raises(guard.PublishBlocked):
            attempt.read_form(dom)
    finally:
        dom.close()


def test_duplicate_submit_buttons_are_not_clicked():
    from xhs_dom import DomCDP

    dom = DomCDP(
        "<button>立即投稿</button><button>立即投稿</button>",
        "window.count=0;document.onclick=()=>window.count++",
    )
    publisher = BilibiliPublisherCore(port=9224)
    publisher.cdp = dom
    try:
        assert publisher._read_publish_button_state(click=True)["status"] == "ambiguous"
        assert dom.evaluate("window.count") == 0
    finally:
        dom.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="仅 macOS 的系统临时目录别名")
def test_tmp_alias_excludes_user_symlinks(case):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory)
        real = root / "real"
        real.mkdir()
        title = real / "title"
        title.write_text("标题")
        assert guard._copy_input(str(title)) == title.resolve()
        (root / "link").symlink_to(title)
        (root / "alias").symlink_to(real)
        for path in [root / "link", root / "alias/title"]:
            case.args[5:7] = ["--title-file", str(path)]
            case.blocked()
            case.ensure.assert_not_called()
        with pytest.raises(guard.PublishBlocked):
            guard._regular(title)

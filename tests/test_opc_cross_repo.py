"""从固定 Git 对象导出代码。隔离数据和会话，真实执行上下游 CLI 及文件占用逻辑。"""

import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import pytest
from test_opc_publish_guard import Scenario, guard, pipeline

BASELINE = "931dc4e265e1573993363754594674f8ffa35770"
REVISION = "495322bee995af31ce14c4922b796ec8084cc96d"
SOURCE = os.environ.get("OPC_TEST_GIT")
pytestmark = pytest.mark.skipif(not SOURCE, reason="未指定只读的 OPC_TEST_GIT 仓库")
SCRIPTS = "skill/video-publish/scripts"
FILES = (
    "workflow/contracts/select_srt_source.py",
    "workflow/contracts/srt_transition_lock.py",
    "workflow/scripts/episode_state.py",
    "workflow/scripts/owner_evidence.py",
    "skill/speech/scripts/speech_runtime.py",
    "skill/visual-motion/scripts/tutorial_review.py",
    "skill/video-publish/tests/test_publish_guard.py",
    "skill/video-publish/tests/publish_test_helper.py",
    *(
        f"{SCRIPTS}/{name}.py"
        for name in (
            "confirmed_publish_source",
            "delivery_receipt",
            "prepare_publish_assets",
            "prepare_publish_copy",
            "publish_copy_policy",
            "publish_guard",
            "publish_paths",
        )
    ),
)


@pytest.fixture(scope="module")
def upstream(tmp_path_factory, request):
    # 只读取固定提交的白名单脚本，不加载源工作树中的任何配置或未跟踪文件。
    tree = tmp_path_factory.mktemp("upstream").resolve()
    revision = getattr(request, "param", REVISION)
    archive = subprocess.check_output(["git", "-C", SOURCE, "archive", revision, "--", *FILES])
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for name in FILES:
            assert tar.getmember(name).isfile()
            dest = tree / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tar.extractfile(name).read())
    return tree


def _install_fixture_tools(root: Path) -> None:
    """子进程只能调用本地媒体工具和测试事件存根，无真实 Orca 可用。"""
    tools = root / "tools"
    tools.mkdir()
    for name in ("ffmpeg", "ffprobe"):
        executable = shutil.which(name)
        assert executable, f"缺少 {name}"
        (tools / name).symlink_to(executable)
    cli = tools / "orca"
    cli.write_text(
        f"#!{sys.executable}\n"
        + """
import json, sys
from pathlib import Path
assert sys.argv[1:4] == ["bot", "item", "show"] and sys.argv[5:] == ["--json"]
item = sys.argv[4]
events = json.loads(Path(__file__).with_name("events.json").read_text())[item]
print(json.dumps({"ok": True, "result": {"item": {"number": item, "lastEventId": events[-1]["id"]},
                                        "events": events}}))
"""
    )
    cli.chmod(0o700)


class Release(Scenario):
    def __init__(self, root, args, body, monkeypatch, platform):
        self.episode = Path(args[1])
        self.video = Path(args[5])
        self.cover = Path(args[7])
        self.state = self.episode / "脚本/episode-state.json"
        self.script = root / SCRIPTS / "publish_guard.py"
        self.account = body["accountId"]
        self.title = body["title"]
        self.body, self.tags = pipeline._extract_topic_tags_from_last_line(body["content"])
        self.events = root / "tools/events.json"
        self.records = root / ".local/发布凭据/尝试" / self.episode.name / platform
        self.calls = []
        self.args = [
            "publish_pipeline",
            "--host",
            "127.0.0.1",
            "--port",
            "9222",
            "--account",
            "edge",
            *args[2:],
            "--title",
            self.title,
            "--content",
            body["content"],
            "--auto-publish",
            "--reuse-existing-tab",
        ]
        monkeypatch.setattr(guard, "ROOT", root)
        self.mock_browser(monkeypatch, platform, use_platform_controls=True)
        if platform == "bilibili":
            self.mock_editor(monkeypatch)
        self.run_cli = subprocess.run
        self.direct_args = [sys.executable, str(self.script), *args]
        self.payload = body

        def traced(command, **kwargs):
            assert command[:2] == [sys.executable, str(self.script)]
            try:
                result = self.run_cli(command, **kwargs)
            except subprocess.CalledProcessError as exc:
                self.calls.append((command, kwargs["input"], exc.returncode, exc.stderr))
                raise
            self.calls.append((command, kwargs["input"], result.returncode, result.stdout))
            return result

        monkeypatch.setattr(subprocess, "run", traced)

    def standalone(self, step, preview=False):
        command = [*self.direct_args, "--step", step]
        if preview:
            command.append("--preview")
        return self.run_cli(
            command, input=json.dumps(self.payload), text=True, capture_output=True, timeout=60
        )

    def mock_editor(self, monkeypatch):
        # 只模拟封面编辑器的画布和文件控件。由真实平台代码决定两次写入、次序和回读。
        send = self.cdp.send

        def dialog(method, params=None):
            if method == "DOM.getDocument":
                return {"root": {"nodeId": 1}}
            if method == "DOM.querySelector":
                return {"nodeId": 2}
            return send(method, params)

        monkeypatch.setattr(self.cdp, "send", dialog)

        def panels():
            labels = {"4_3": "首页推荐封面", "16_9": "个人空间封面"}
            completed = self.socket.uploads[::-1].index(str(self.video))
            return {
                "editorOpen": True,
                "panels": {
                    key: {
                        "title": label,
                        "active": True,
                        "opaquePixels": 1,
                        "fingerprint": "new" if i < completed else "old",
                    }
                    for i, (key, label) in enumerate(labels.items())
                },
            }

        monkeypatch.setattr(self.publisher, "_read_cover_editor_state", panels)
        monkeypatch.setattr(self.publisher, "_select_cover_panel", lambda *_: "old")
        monkeypatch.setattr(self.publisher, "_complete_cover_editor", lambda: None)
        monkeypatch.setattr(self.publisher, "_dispatch_cover_input_events", lambda: None)

    def evaluate(self, expression):
        if ".cover-empty-pill" in expression:
            self.after_video()
            return True
        if "control.click()" in expression and "if (!false)" in expression:
            self.wait()
            return {"status": "ready"}
        if "const read = selector" in expression:
            return {"title": self.title, "body": self.body, "tags": [tag[1:] for tag in self.tags]}
        return super().evaluate(expression)

    def replay(self, index: int, **changes):
        command, stdin, _, _ = self.calls[index]
        payload = json.dumps({**json.loads(stdin), **changes}, ensure_ascii=False)
        return self.run_cli(command, input=payload, capture_output=True, text=True, timeout=60)

    def revoke(self):
        data = json.loads(self.events.read_text())
        data["2"].append(
            {"id": "e4", "kind": "commented", "actor": {"kind": "owner"}, "data": {"text": "撤回"}}
        )
        self.events.write_text(json.dumps(data))


@pytest.fixture
def release(upstream, tmp_path, monkeypatch, request):
    platform = getattr(request, "param", "bilibili")
    tmp = tmp_path.resolve()
    root = tmp / "project"
    shutil.copytree(upstream, root)
    _install_fixture_tools(root)
    # 仅数据准备使用上游测试夹具。正式调用是独立解释器，不继承夹具的函数替换。
    with monkeypatch.context() as prep:
        prep.delitem(sys.modules, "publish_guard", raising=False)
        prep.setattr(
            sys,
            "path",
            [str(upstream / "skill/video-publish/tests"), str(upstream / SCRIPTS), *sys.path],
        )
        module = runpy.run_path(str(upstream / "skill/video-publish/tests/test_publish_guard.py"))
        api = module["guard"]
        prep.setattr(sys.modules["publish_test_helper"], "FFMPEG", root / "tools/ffmpeg")
        args, body, events = module["release"].__wrapped__(tmp, prep)
        topic = Path(args[1])
        api.state.init_state(topic)
        vertical = topic / "封面" / f"竖屏-{topic.name}.png"
        for slot, path in (
            ("finalVideo", Path(args[5])),
            ("coverVertical", vertical),
            ("coverHorizontal", Path(args[7])),
            ("publishDraft", topic / "脚本/发布稿.md"),
        ):
            state, _ = api.state.set_asset(topic, slot, path)
        state["stage"] = "phase3_publish"
        state["gates"]["gate3"]["status"] = "approved"
        api.state._atomic_write_if_changed(topic / "脚本/episode-state.json", state)
        private = root / ".local/发布凭据" / topic.name
        grant = json.loads((private / "发布.json").read_text())
        grant["item"] = 3
        preview = private / "预填.json"
        preview.write_text(json.dumps(grant))
        preview.chmod(0o600)
        events[3] = json.loads(json.dumps(events[2]))
        _, digest = api.validate_delivery_receipt_with_hash(topic, project_root=root)
        events[3][1]["data"]["ask"]["questions"][0]["prompt"] = api.owner.prompt(
            *api.release_scope(topic, digest, grant, True)
        )
        (root / "tools/events.json").write_text(json.dumps(events))
        if platform == "kuaishou":
            args[3], args[7] = platform, str(vertical)
            body.update(api.build_publish_copy(topic / "脚本/发布稿.md", platform))
    monkeypatch.setenv("PATH", str(root / "tools"))
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return Release(root, args, body, monkeypatch, platform)


def test_preview_then_direct_and_repeat(release, capsys):
    r = release
    state = r.state.read_bytes()
    r.args[-2] = "--preview"
    pipeline.main()
    assert [row[2] for row in r.calls] == [0] * 3
    assert r.replay(0).returncode == 0
    assert r.replay(0, attemptId=str(uuid4())).returncode == 2
    assert all("--preview" in row[0] for row in r.calls)
    assert not (r.records / "upload.json").exists() and not r.socket.clicks
    r.args[-2] = "--auto-publish"
    pipeline.main()
    assert r.socket.uploads == [str(r.video), str(r.cover), str(r.cover)] * 2
    assert r.socket.clicks == 1 and r.state.read_bytes() == state
    assert "CLICKED_AWAITING_TERMINAL_CHECK" in capsys.readouterr().out
    direct = r.calls[3:]
    assert [cmd[cmd.index("--step") + 1] for cmd, *_ in direct] == ["upload"] * 3 + ["submit"]
    assert len({raw for _, raw, _, _ in direct}) == len({out for *_, out in direct}) == 1
    attempt = json.loads(direct[0][1])["attemptId"]
    assert UUID(attempt).version == 4 and attempt != json.loads(r.calls[0][1])["attemptId"]
    assert json.loads((r.records / "submit.json").read_text()) == {
        "attemptId": attempt,
        "deliverySha256": json.loads(direct[0][3])["deliverySha256"],
    }
    assert r.replay(-1).returncode == r.replay(-2).returncode == 2


@pytest.mark.parametrize("problem", ["wrong_id", "wrong_text", "revoked", "stage", "no_binding"])
def test_stop_before_first_upload(release, problem):
    r = release
    if problem == "wrong_id":
        r.account = "456"
    elif problem == "wrong_text":
        r.args[r.args.index("--content") + 1] += " #改动"
    elif problem == "revoked":
        r.revoke()
    elif problem == "no_binding":
        (guard.ROOT / ".local/发布凭据/主号/bilibili.json").unlink()
    else:
        data = json.loads(r.state.read_text())
        data["stage"] = "phase2_mg_assembly"
        r.state.write_text(json.dumps(data))
    r.blocked()
    assert [c[2] for c in r.calls] == [2] and not r.records.exists()


@pytest.mark.parametrize("problem", ["changed_id", "revoked", "draft", "video", "vertical", "cover"])
def test_drift_after_upload(release, problem):
    r = release

    def change():
        if problem == "changed_id":
            r.account = "456"
        elif problem == "revoked":
            r.revoke()
        else:
            paths = {
                "draft": r.episode / "脚本/发布稿.md",
                "video": r.video,
                "cover": r.cover,
                "vertical": r.episode / "封面" / f"竖屏-{r.episode.name}.png",
            }
            path = paths[problem]
            path.write_bytes(path.read_bytes() + b"!")

    if problem == "cover":
        r.after_video.side_effect = change
        r.blocked(1)
    else:
        r.wait.side_effect = change
        r.blocked(3)
    assert not (r.records / "submit.json").exists()
    assert [c[2] for c in r.calls] == [0] * len(r.socket.uploads) + (
        [] if problem == "changed_id" else [2]
    )


@pytest.mark.parametrize("release", ["kuaishou"], indirect=True)
def test_no_kuaishou_identity(release, capsys):
    release.blocked()
    assert not release.calls and "快手当前账号 ID" in capsys.readouterr().err


def test_unknown_outcome_cannot_restart(release, monkeypatch, capsys):
    r = release

    def lose_response(expression):
        result = r.evaluate(expression)
        if r.socket.clicks:
            raise ConnectionError("模拟已点击后断线")
        return result

    monkeypatch.setattr(r.cdp, "evaluate", lose_response)
    with pytest.raises(SystemExit):
        pipeline.main()
    assert "PUBLISH_OUTCOME_UNKNOWN" in capsys.readouterr().out
    assert len(r.calls) == 4 and r.socket.clicks == 1
    monkeypatch.setattr(r.cdp, "evaluate", r.evaluate)
    with pytest.raises(SystemExit):
        pipeline.main()
    assert len(r.socket.uploads) == 3 and r.socket.clicks == 1
    assert len(r.calls) == 5 and r.calls[-1][2] == 2


def test_concurrent_submit_and_other_attempt(release):
    r = release

    results = []
    other_attempt = []

    def race():
        other_attempt.append(r.replay(0, attemptId=str(uuid4())).returncode)
        command, raw, _, _ = r.calls[0]
        submit = [*command]
        submit[submit.index("--step") + 1] = "submit"

        def compete(_):
            return r.run_cli(submit, input=raw, capture_output=True, text=True, timeout=60)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results.extend(pool.map(compete, range(4)))

    r.wait.side_effect = race
    r.blocked(3)
    r.wait.assert_called_once()
    assert other_attempt == [2]
    assert sorted(row.returncode for row in results) == [0, 2, 2, 2]
    assert [row.stdout for row in results if row.returncode == 0] == [r.calls[0][3]]
    assert [row[2] for row in r.calls] == [0, 0, 0, 2]


@pytest.mark.skipif(sys.platform != "darwin", reason="仅 macOS 的系统临时目录别名")
def test_upstream_copy_files_under_system_tmp(release):
    r = release
    with TemporaryDirectory(dir="/tmp") as directory:
        files = ["--title-file", f"{directory}/title.txt", "--content-file", f"{directory}/content.txt"]
        r.run_cli(
            [
                sys.executable,
                str(r.script.with_name("prepare_publish_copy.py")),
                str(r.episode),
                "--platform",
                "bilibili",
                *files,
            ],
            check=True,
        )
        r.args[r.args.index("--title") : -2] = files
        pipeline.main()
        assert r.socket.clicks == 1


STATUSES = ["submitted", "published", "queued_uploading"]


def record_status(r, status, platform="bilibili"):
    data = json.loads(r.state.read_text())
    data["publish"]["autoPlatforms"][platform] = {"status": status}
    r.state.write_text(json.dumps(data))
    assert not r.records.parent.exists()


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("preview", [False, True])
def test_existing_state_without_attempts(release, status, preview):
    r = release
    record_status(r, status)
    upstream = r.standalone("upload", preview)
    assert upstream.returncode == 2 and "此平台已上传或提交" in upstream.stderr
    if preview:
        r.args[-2] = "--preview"
    r.blocked()
    assert len(r.calls) == 1 and "此平台已上传或提交" in r.calls[0][3]
    assert not r.records.parent.exists()


def test_preview_after_submission(release):
    r = release
    pipeline.main()
    assert len(r.socket.uploads) == 3 and r.socket.clicks == 1
    preview = r.standalone("upload", preview=True)
    assert preview.returncode == 2 and "已有提交记录" in preview.stderr
    r.args[-2] = "--preview"
    with pytest.raises(SystemExit) as error:
        pipeline.main()
    assert error.value.code == 2 and len(r.socket.uploads) == 3 and r.socket.clicks == 1
    assert len(r.calls) == 5 and "已有提交记录" in r.calls[-1][3]


def test_unrelated_platform_does_not_block(release):
    r = release
    record_status(r, "published", platform="kuaishou")
    assert r.standalone("upload", preview=True).returncode == 0
    pipeline.main()
    assert len(r.socket.uploads) == 3 and r.socket.clicks == 1


@pytest.mark.parametrize("upstream", [BASELINE], indirect=True)
@pytest.mark.parametrize("status", [*STATUSES, "after_click"])
def test_old_guard_counterexamples(upstream, release, status):
    """负对照只跑固定旧版本，证明同一测试能捕获历史失效。"""
    r = release
    if status == "after_click":
        pipeline.main()
        r.args[-2] = "--preview"
    else:
        record_status(r, status)
    start = len(r.socket.uploads)
    pipeline.main()
    assert len(r.socket.uploads) - start == 3 and r.socket.clicks == 1
    assert all(c[2] == 0 for c in r.calls)


def test_supplement_cannot_bypass_normal_release(release):
    r = release
    grant = guard.ROOT / ".local/发布凭据" / r.episode.name / "发布.json"
    original = grant.read_bytes()
    grant.write_text(json.dumps({**json.loads(original), "supplement": True}))
    result = r.standalone("upload")
    assert result.returncode == 2 and "制作中不能走补发" in result.stderr
    r.blocked()
    assert "制作中不能走补发" in r.calls[-1][3] and not r.records.exists()

    # 仅移动隔离夹具。普通授权在归档后无效，补发必须是另一次本人事件。
    archived = r.episode.parents[1] / "已发布" / r.episode.name
    archived.parent.mkdir()
    r.episode.rename(archived)
    for argv in [r.args, r.direct_args]:
        argv[:] = [part.replace(str(r.episode), str(archived)) for part in argv]
    grant.write_bytes(original)
    assert "已发布目录禁止普通" in r.standalone("upload").stderr
    r.blocked()
    assert len(r.calls) == 1
    grant.write_text(json.dumps({**json.loads(original), "supplement": True}))
    assert r.standalone("upload").returncode == 2

    events = json.loads(r.events.read_text())
    grant.write_text(json.dumps({**json.loads(original), "item": 4, "supplement": True}))
    events["4"] = json.loads(json.dumps(events["2"]))
    question = events["4"][1]["data"]["ask"]["questions"][0]
    question["prompt"] = question["prompt"].replace("是否确认发布？", "是否确认已核实此前结果并补发？")
    r.events.write_text(json.dumps(events))
    result = r.standalone("upload")
    assert result.returncode == 0, result.stderr
    assert r.standalone("submit").returncode == 0
    assert r.standalone("submit").returncode == 2
    r.blocked()
    r.ensure.assert_called_once()
    assert len(r.calls) == 1


def test_expired_matching_grant(release):
    r = release
    grant = guard.ROOT / ".local/发布凭据" / r.episode.name / "发布.json"
    expiry = "2000-01-01T00:00:00+00:00"
    grant.write_text(json.dumps({**json.loads(grant.read_text()), "expiresAt": expiry}))
    events = json.loads(r.events.read_text())
    question = events["2"][1]["data"]["ask"]["questions"][0]
    line, scope = question["prompt"].split("\n", 1)
    question["prompt"] = (
        line
        + "\n"
        + json.dumps({**json.loads(scope), "expiresAt": expiry}, sort_keys=True, ensure_ascii=False)
    )
    r.events.write_text(json.dumps(events))
    r.blocked()
    assert len(r.calls) == 1 and "本人授权已过期" in r.calls[0][3]


def test_platform_completed_during_processing(release):
    r = release

    def mark_submitted():
        data = json.loads(r.state.read_text())
        data["publish"]["autoPlatforms"]["bilibili"] = {"status": "submitted"}
        r.state.write_text(json.dumps(data))

    r.wait.side_effect = mark_submitted
    r.blocked(3)
    assert [row[2] for row in r.calls] == [0, 0, 0, 2]
    assert "此平台已上传或提交" in r.calls[-1][3] and not (r.records / "submit.json").exists()

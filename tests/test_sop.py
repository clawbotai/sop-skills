import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/sop-dev"
sys.path.insert(0, str(SKILL))

import sop_cast
from sop_core import git_scope, probe, routing, runner, state


class LocalCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for context in (
            patch.dict(os.environ, HOME=tmp.name, TMPDIR=tmp.name, GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=os.devnull, PYTHONDONTWRITEBYTECODE="1"),
            patch.object(tempfile, "tempdir", tmp.name),
            patch.object(state, "STATE_DIR", self.home),
            patch.object(state, "RUNS_PATH", self.home / "runs.json"),
            patch.object(state, "COOLDOWNS_PATH", self.home / "cooldowns.json"),
            patch.object(probe, "INVENTORY_PATH", self.home / "inventory.json"),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.config = state.load_routing()


class RoutingTests(LocalCase):
    def test_policy_intersection_and_union(self):
        self.config["default_policy"] = {"allowed_providers": ["a", "b", "c"], "blocked_providers": ["x"]}
        state.save_json(self.home / ".sop-dev.json", {"allowed_providers": ["a", "b", "d"], "blocked_providers": ["b"]})
        policy = routing.resolve_policy(self.config, self.home / "sub", "b,c,d,x")
        self.assertEqual(policy["allowed_providers"], ["b"])
        self.assertEqual(policy["blocked_providers"], ["b", "x"])
        self.assertFalse(any(routing.provider_allowed(p, policy) for p in "abcdx"))

    def test_null_empty_and_disjoint(self):
        self.assertTrue(routing.provider_allowed("a", {"allowed_providers": None}))
        self.assertFalse(routing.provider_allowed("a", {"allowed_providers": []}))
        for allowed, cli in [([], "openai"), (["openai"], "zhipu"), (None, "")]:
            state.save_json(self.home / ".sop-dev.json", {"allowed_providers": allowed})
            policy = routing.resolve_policy(self.config, self.home, cli)
            self.assertEqual(routing.build_candidates(self.config, ["codex", "zcode"], "dev", policy)[0], [])

    def test_unknown_model_cannot_borrow_provider(self):
        cands, notes = routing.build_candidates(self.config, ["codex"], "dev", {"allowed_providers": ["openai"]},
                                                 override_model="unknown-model")
        self.assertEqual(cands, [])
        self.assertIn("未登记", notes[0])

    def test_provider_part_of_key(self):
        self.config["tiers"] = {"high": [dict(member="codex", model="m", provider=p) for p in "aba"]}
        cands, _ = routing.build_candidates(self.config, ["codex"], "dev", {})
        self.assertEqual([c["provider"] for c in cands], ["a", "b"])

    def test_official_members_only(self):
        for name in ("antigravity", "gemini"):
            self.assertFalse(routing.violates_gemini_compliance(name, "google", None, self.config))
        self.config["allowed_gemini_members"] = ["wrapper"]
        for provider, model in [("google", None), ("x", "Google/foo"), ("x", "GEMINI-pro"), ("antigravity", "m")]:
            self.assertTrue(routing.violates_gemini_compliance("wrapper", provider, model, self.config))
        cands, _ = routing.build_candidates(self.config, ["wrapper"], "dev", {}, "wrapper", override_model="gemini")
        self.assertEqual(cands, [])

    def test_cooldown_and_expiry(self):
        state.set_cooldown("member:codex", 2, "timeout")
        cds = state.load_active_cooldowns()
        self.assertFalse(state.load_active_cooldowns(time.time() + 180))
        for ignore, first in [(False, "zcode"), (True, "codex")]:
            cands, _ = routing.build_candidates(self.config, ["codex", "zcode"], "dev", {},
                                                 cooldowns=cds, ignore_cooldown=ignore)
            self.assertEqual(cands[0]["member"], first)

    def test_local_override_and_atomic_failure(self):
        path = self.home / "routing.json"
        state.save_json(path, {"cast_script": "local.py"})
        updated = state.load_routing()
        self.assertEqual(updated["cast_script"], "local.py")
        self.assertEqual(updated["tiers"], self.config["tiers"])
        with self.assertRaises(TypeError):
            state.save_json(path, {"bad": object()})
        self.assertEqual(list(self.home.iterdir()), [path])
        self.assertEqual(state.load_json(path), {"cast_script": "local.py"})

    def test_stop_before_quota_and_cooldown(self):
        for rc, error in [(2, "账号已被停用"), (0, "PERMISSION_DENIED"), (3, "429")]:
            with patch.object(sop_cast, "run_streaming", return_value=(rc, "原回答", f"[cast] 429 {error}")) as run, \
                    patch.object(sys, "argv", ["sop_cast.py", "run", "research", str(self.home), "task"]), \
                    patch.object(sop_cast, "detect_available_members", return_value=["codex", "zcode"]), \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                self.assertNotEqual(sop_cast.main(), 0)
                run.assert_called_once()
                if rc == 3:
                    self.assertIn("原回答", out.getvalue())
                self.assertEqual(state.load_active_cooldowns(), {})

    def test_progress_log_keeps_quiet_child_alive(self):
        path = self.home / "progress log"
        child = """
import sys, time
with open(sys.argv[1], "w") as log:
    print("[cast] 已交给 test，进度日志：" + log.name, file=sys.stderr, flush=True)
    for _ in range(12):
        print("step", file=log, flush=True)
        time.sleep(0.1)
print("done")
"""
        with redirect_stderr(io.StringIO()) as live:
            rc, out, _ = runner.run_streaming([sys.executable, "-c", child, str(path)], dict(os.environ), 0.6)
        self.assertEqual((rc, out.strip()), (0, "done"))
        self.assertIn(str(path), live.getvalue())

    def test_stream_and_stall(self):
        cmd = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(15)"]
        with redirect_stderr(io.StringIO()):
            rc, out, err = runner.run_streaming(cmd, dict(os.environ), 0.4)
        self.assertEqual((rc, out.strip()), (2, "ready"))
        self.assertIn("无进展超时", err)


class GitTests(LocalCase):
    def setUp(self):
        super().setUp()
        # 仅复制本地已有 HEAD，不建提交，不改源仓库索引。
        self.repo = self.home / "repo"
        subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(ROOT), str(self.repo)], check=True)
        self.file = self.repo / "README.md"
        self.sub = self.repo / "skills"

    def test_empty_explicit_and_automatic_even_with_patch_reference(self):
        self.file.write_text("outside")
        for directory, scope, files in [(self.repo, "skills", None), (self.repo, None, ".gitignore"), (self.sub, None, None)]:
            with self.assertRaisesRegex(ValueError, "没有可审改动"):
                with git_scope.scoped_task(directory, "看一下 previous.patch", scope, files):
                    self.fail("空范围不应派发")

    def test_reject_unsafe_paths(self):
        (self.sub / "escape").symlink_to(self.repo)
        for bad in ("", "..", "a/../../x", "/etc", "C:\\x", ":(top)", ":!", ":/", "escape/README.md"):
            for scope, files in [(bad, None), (None, bad)]:
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "不安全"):
                    with git_scope.scoped_task(self.sub, "diff --git", scope, files):
                        self.fail()
        with self.assertRaisesRegex(ValueError, "超出"):
            with git_scope.scoped_task(self.repo, "task", "skills", "README.md"):
                self.fail()

    def test_scoped_untracked_and_cleanup(self):
        self.file.write_text("outside-secret")
        (self.sub / "新 文件").write_text("inside-only")
        with git_scope.scoped_task(self.sub, "task") as task:
            patch_path = Path(task).parent / "changes.diff"
            self.assertIn("inside-only", patch_path.read_text())
            self.assertNotIn("outside-secret", patch_path.read_text())
        self.assertFalse(patch_path.parent.exists())

    def test_literal_glob_and_tracked_diff(self):
        self.file.write_text("changed")
        with self.assertRaisesRegex(ValueError, "没有可审"):
            with git_scope.scoped_task(self.repo, "task", files="*.md"):
                self.fail()
        with git_scope.scoped_task(self.repo, "task", files="README.md") as task:
            self.assertIn("+changed", (Path(task).parent / "changes.diff").read_text())

    def test_git_error_does_not_dispatch(self):
        with patch.object(git_scope.subprocess, "run", return_value=subprocess.CompletedProcess([], 128, b"", b"git broke")), \
                self.assertRaisesRegex(RuntimeError, "git broke"):
            with git_scope.scoped_task(self.repo, "task", files="README.md"):
                self.fail()

    def test_dirty_rewrite_staging_deletion_and_untracked(self):
        self.file.write_text("aa")
        first = git_scope.git_snapshot(self.sub)
        self.assertIsNotNone(first)
        self.file.write_text("bb")
        self.assertNotEqual(first, git_scope.git_snapshot(self.sub))
        snapshots = []
        for value in ["cc", "dd"]:
            self.file.write_text(value)
            subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
            self.file.write_text("same")
            snapshots.append(git_scope.git_snapshot(self.repo))
        self.assertNotEqual(*snapshots)
        self.file.unlink()
        self.assertIsNotNone(git_scope.git_snapshot(self.repo))
        large = self.repo / "a\nb"
        large.write_bytes(b"a" * 1_100_000)
        first = git_scope.git_snapshot(self.repo)
        large.write_bytes(b"a" * 1_099_999 + b"b")
        self.assertNotEqual(first, git_scope.git_snapshot(self.repo))

    def test_dev_failure_blocks_retry_if_changed_or_unknown(self):
        self.file.write_text("dirty")

        def partial(*args, **kwargs):
            self.file.write_text("partial")
            return 2, "", "[cast] 429"

        for snapshot in (git_scope.git_snapshot, lambda directory: None):
            with patch.object(sop_cast, "git_snapshot", snapshot), patch.object(sop_cast, "run_streaming", side_effect=partial) as run, \
                    patch.object(sop_cast, "detect_available_members", return_value=["codex", "zcode"]), \
                    patch.object(sys, "argv", ["sop_cast.py", "run", "dev", str(self.repo), "task", "--allow-dirty"]), \
                    redirect_stderr(io.StringIO()) as err:
                self.assertEqual(sop_cast.main(), 2)
                self.assertIn("停止", err.getvalue())
                run.assert_called_once()
                self.assertEqual(state.load_active_cooldowns(), {})


class ProbeTests(LocalCase):
    def test_independent_failures_and_stale_only_with_authority(self):
        state.save_json(self.home / ".codex/models_cache.json", {"models": [{"slug": "cached"}]})
        members = ["slow", "bad", "plain", "codex", "live"]
        self.config["tiers"] = {"high": [dict(member=m, model="old") for m in members]}
        prose = "模型：它没给出可选项，只能用它自己的默认\n深度：它没给出可选项，只能用它自己的默认"
        responses = [
            subprocess.TimeoutExpired([], 30),
            subprocess.CompletedProcess([], 1, "模型：fake", "出错"),
            subprocess.CompletedProcess([], 0, prose, ""),
            subprocess.CompletedProcess([], 0, prose, ""),
            subprocess.CompletedProcess([], 0, "模型：one、two\n深度：high、low", ""),
        ]
        args = argparse.Namespace(save=True, json=True)
        with patch.object(probe.subprocess, "run", side_effect=responses), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(probe.cmd_probe(args, self.config, members), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data, state.load_json(probe.INVENTORY_PATH)["members"])
        self.assertEqual([data[m]["status"] for m in members], ["failed", "failed", "unsupported", "cached_only", "ok"])
        for name in members[:-1]:
            self.assertEqual(data[name]["stale_in_routing"], [])
        self.assertEqual(data["live"]["stale_in_routing"], ["old"])
        self.assertEqual(data["plain"]["discovered_models"], [])
        self.assertEqual(data["plain"]["efforts"], [])
        self.assertEqual(data["codex"]["discovered_models"], ["cached"])

    def test_compliance_aborts_even_on_timeout_or_success(self):
        for response in [subprocess.TimeoutExpired([], 30, stderr=b"429 violation of Terms"),
                         subprocess.CompletedProcess([], 0, "账号已被停用", "")]:
            with patch.object(probe.subprocess, "run", side_effect=[response]) as run, \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                args = argparse.Namespace(save=True, json=True)
                self.assertEqual(probe.cmd_probe(args, self.config, ["one", "two"]), 2)
                run.assert_called_once()
                self.assertIn("合规停机", err.getvalue())
                self.assertTrue(state.load_json(probe.INVENTORY_PATH)["members"]["one"]["compliance_stop"])

    def test_local_profiles(self):
        state.save_json(self.home / ".claude/settings.json", {"model": "claude-local"})
        state.save_json(self.home / ".zcode/v2/provider_config.json", {"modelId": "z", "token": {"modelId": "secret"}})
        path = self.home / ".dsh/profiles/desktop/cordis.patch.yml"
        path.parent.mkdir(parents=True)
        path.write_text('  name: "@deepseek-ai/dsh-llm-pi-ai"\n      deepseek:\n          - id: dsh-model\n')
        with patch.object(probe.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, "", "")):
            for member, expected in [("zcode", "z"), ("claude", "claude-local"), ("dsh", '["deepseek","dsh-model"]')]:
                entry = probe.probe_member("cast.py", member)
                self.assertEqual(entry["status"], "cached_only")
                self.assertEqual(entry["discovered_models"], [expected])
                self.assertIn("退出码 2", entry["error"])


class InstallTests(LocalCase):
    def setUp(self):
        super().setUp()
        self.link = self.home / ".codex/skills/sop-dev"
        self.link.parent.mkdir(parents=True)
        self.target = self.home / ".agents/skills/sop-dev"
        tmp_mock = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_mock.cleanup)
        self.mock_repo = Path(tmp_mock.name) / "mock-khazix"
        ac = self.mock_repo / "agent-cast"
        ac.mkdir(parents=True)
        (ac / "cast.py").write_text(
            "import json, pathlib, sys\n"
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "cfg = pathlib.Path.home() / '.config/agent-cast/config.json'\n"
            "if cmd == 'setup':\n"
            "    cfg.parent.mkdir(parents=True, exist_ok=True)\n"
            "    cfg.write_text(json.dumps({'members': {}}))\n"
            "    print('setup ok')\n"
            "elif cmd == 'show':\n"
            "    print('show ok')\n"
            "elif cmd == 'models':\n"
            "    print('模型：mock-model')\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q"], cwd=self.mock_repo, check=True)
        subprocess.run(["git", "add", "."], cwd=self.mock_repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
                       cwd=self.mock_repo, check=True)

    def install(self, *args):
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), "--agent-cast-repo", str(self.mock_repo), *args],
            capture_output=True, text=True,
        )

    def test_auto_installs_and_checks_agent_cast(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        cast_py = self.home / ".agents/skills/agent-cast/cast.py"
        self.assertTrue(cast_py.is_file())
        self.assertEqual((self.home / ".codex/skills/agent-cast").resolve(), cast_py.parent)
        self.assertTrue((self.home / ".config/agent-cast/config.json").is_file())
        self.assertIn("依赖检查 agent-cast 正常可用", result.stdout)
        again = self.install()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("依赖检查 agent-cast 已安装", again.stdout)

    def test_dry_run_no_files(self):
        before = list(self.home.rglob("*"))
        result = self.install("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("probe --save", result.stdout)
        self.assertEqual(list(self.home.rglob("*")), before)

    def test_conflict_then_force_and_idempotent(self):
        self.link.mkdir()
        (self.link / "mine").write_text("private")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.install("--dry-run", "--force").returncode, 0)
        self.assertEqual((self.link / "mine").read_text(), "private")
        result = self.install("--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        backup, = self.link.parent.glob("sop-dev.bak.*")
        self.assertEqual((backup / "mine").read_text(), "private")
        self.assertEqual(self.link.resolve(), self.target)
        self.assertTrue((self.home / ".config/sop-dev/inventory.json").is_file())
        self.assertTrue((self.home / ".config/agent-cast/scenes/verify.md").is_file())
        inode = self.link.lstat().st_ino
        again = self.install()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.link.lstat().st_ino, inode)

    def test_foreign_symlink_is_backed_up_as_link(self):
        foreign = self.home / "foreign"
        foreign.mkdir()
        self.link.symlink_to(foreign)
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(self.link.resolve(), foreign)
        result = self.install("--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        backup, = self.link.parent.glob("sop-dev.bak.*")
        self.assertTrue(backup.is_symlink())
        self.assertEqual(backup.resolve(), foreign)
        self.assertEqual(self.link.resolve(), self.target)

    def test_conflict_at_canonical_and_scene_before_any_write(self):
        self.target.mkdir(parents=True)
        scene = self.home / ".config/agent-cast/scenes/verify.md"
        scene.parent.mkdir(parents=True)
        scene.write_text("old")
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(self.target), result.stderr)
        self.assertIn(str(scene), result.stderr)
        self.assertFalse(self.link.is_symlink())
        self.assertEqual(scene.read_text(), "old")


class CommandTests(LocalCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, str(SKILL / "sop_cast.py"), *map(str, args)],
                              capture_output=True, text=True, cwd=self.home)

    def test_effective_model_guard(self):
        config = self.home / ".config/agent-cast/config.json"
        for scene_model, member_model in [("google/alias", "ordinary"), (None, "gemini-pro")]:
            state.save_json(config, {
                "members": {"zcode": {"cmd": [sys.executable], "model": member_model}},
                "scenes": {"work": {"set": {"zcode": {"model": scene_model}}}},
            })
            result = self.cli("plan", "dev", self.home)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("合规拦截", result.stdout)

    def test_dry_run_retry_and_cooldown_without_installation(self):
        result = self.cli("run", "dev", self.home, "task", "--dry-run", "--simulate", "quota",
                          "--to", "codex", "--tier", "high", "--me", "none", "--providers", "openai,zhipu",
                          "--avoid", "dsh", "--effort", "high", "--allow-dirty", "--force", "--no-cooldown",
                          "--timeout", "2", "--stall-timeout", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("switched=True", result.stdout)
        self.assertIn("provider=zhipu", result.stdout)
        self.assertEqual(self.cli("cooldown", "show").returncode, 0)
        self.assertEqual(self.cli("cooldown", "clear").returncode, 0)
        self.assertFalse((self.home / ".config").exists())

    def test_empty_scope_returns_nonzero_before_dispatch(self):
        result = self.cli("run", "review", ROOT, "task", "--files", "not-a-changed-file", "--dry-run")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("没有可审改动", result.stderr)
        self.assertNotIn("[dry-run]", result.stdout)

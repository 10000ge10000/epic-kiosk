"""不访问 Docker、Git 仓库、网络或实际配置，模拟发布脚本的成功与故障路径。"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "scripts").mkdir()
        (self.root / "bin").mkdir()
        self.script = self.root / "scripts/safe_deploy.sh"
        shutil.copy(Path(__file__).resolve().parents[1] / "scripts/safe_deploy.sh", self.script)
        (self.root / "pyproject.toml").write_text('[project]\nversion = "0.5.0"\n')
        self.mock("scripts/predeploy_check.sh", '[[ "$CASE" != "preflight-error" ]]')
        self.mock("bin/git", "if [[ $1 == rev-parse ]]; then echo abcdef0; fi")
        self.mock(
            "bin/curl",
            r"""
revision="$GIT_SHA"
[[ "$CASE" != mismatch ]] || revision=stale
printf '{"build_time":"%s","git_sha":"%s","version":"0.5.0"}' "$BUILD_TIME" "$revision"
""",
        )
        self.mock(
            "bin/docker",
            r"""
case "$1 $2" in
    "compose ps") echo "$4" ;;
    "compose top")
        if [[ "$CASE" == busy ]]; then echo "app/deploy.py"; else echo "worker.py"; fi ;;
    "inspect --format")
        if [[ -f switched && ! -f restored ]]; then echo "new-$4"; else echo "old-$4"; fi ;;
    "image tag")
        echo "tag $3 $4" >> events
        if [[ "$4" == *:local ]]; then touch restored; fi ;;
    "image inspect")
        if [[ "$5" == *-web:local ]]; then echo new-web; else echo new-worker; fi ;;
    "compose build") echo build >> events ;;
    "compose up")
        echo "up $*" >> events
        touch switched ;;
    "compose exec")
        if [[ "$4" == web ]]; then echo 0; exit 0; fi
        shift 6
        case "$1" in
            SET)
                if [[ "$CASE" == lock && "$2" == deploy:lock ]]; then exit 0; fi
                echo "$3" > "$2"; echo OK ;;
            GET) cat "$2" ;;
            EXISTS) echo 0 ;;
            EVAL) echo "release $4" >> events ;;
            *) exit 12 ;;
        esac ;;
    *) exit 13 ;;
esac
""",
        )

    def mock(self, filename, content):
        path = self.root / filename
        path.write_text("#!/usr/bin/env bash\nset -eu\n" + content + "\n")
        path.chmod(0o700)

    def execute(self, case):
        result = subprocess.run(
            ["bash", str(self.script), "--idle-timeout", "1"],
            cwd=self.root,
            timeout=15,
            capture_output=True,
            text=True,
            env={"PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"], "CASE": case},
        )
        log = (self.root / "events").read_text()
        self.assertNotIn("breaker:proxy_pool", log)
        self.assertNotIn("web worker redis", log)
        return result.returncode, log

    def test_success_checks_both_services_and_leaves_redis_alone(self):
        code, log = self.execute("success")
        self.assertEqual(code, 0)
        self.assertEqual(log.count("up compose up"), 1)
        self.assertIn("--no-deps --no-build --wait", log)
        self.assertIn("release deploy:pause", log)
        self.assertIn("release deploy:lock", log)

    def test_wrong_version_rolls_back_both_images(self):
        code, log = self.execute("mismatch")
        self.assertNotEqual(code, 0)
        self.assertEqual(log.count("up compose up"), 2)
        self.assertIn("tag old-web epic-kiosk-web:local", log)
        self.assertIn("tag old-worker epic-kiosk-worker:local", log)

    def test_preflight_failure_never_restarts(self):
        code, log = self.execute("preflight-error")
        self.assertNotEqual(code, 0)
        self.assertNotIn("up compose", log)

    def test_locked_deploy_never_builds(self):
        code, log = self.execute("lock")
        self.assertNotEqual(code, 0)
        self.assertNotIn("build", log)
        self.assertNotIn("release", log)

    def test_busy_worker_never_restarted(self):
        code, log = self.execute("busy")
        self.assertEqual(code, 3)
        self.assertNotIn("up compose", log)
        self.assertIn("release deploy:pause", log)

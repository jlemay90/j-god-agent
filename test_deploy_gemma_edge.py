import hashlib
import logging
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import deploy_gemma_edge as dge


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["adb"], returncode=returncode, stdout=stdout, stderr=stderr)


class DeployGemmaEdgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.logger = logging.getLogger("test_deploy_gemma_edge")
        self.logger.handlers.clear()
        self.logger.addHandler(logging.NullHandler())
        self.logger.propagate = False

    def test_compute_local_sha256(self) -> None:
        payload = b"gemma-edge-test-weights-payload"
        expected = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "gemma.litertlm"
            bundle.write_bytes(payload)
            self.assertEqual(dge.compute_local_sha256(bundle), expected)

    def test_validate_remote_dir_normalizes_and_rejects_invalid(self) -> None:
        self.assertEqual(dge.validate_remote_dir("/data/local/tmp/llm"), "/data/local/tmp/llm/")
        self.assertEqual(dge.validate_remote_dir("/data/local/tmp/llm///"), "/data/local/tmp/llm/")
        self.assertEqual(dge.validate_remote_dir("/"), "/")
        self.assertEqual(dge.validate_remote_dir("/data/local/tmp/my models"), "/data/local/tmp/my models/")

        for bad in ("", "   ", "relative/path", "/data/../etc", "/data/tmp\nrm", "/data/tmp\x00bad"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    dge.validate_remote_dir(bad)

        with self.assertRaises(ValueError):
            dge.validate_source_name("bad/name.task")
        with self.assertRaises(ValueError):
            dge.validate_source_name("bad\\name.task")

    def test_check_adb_device_scenarios(self) -> None:
        banner_and_one = (
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
            "List of devices attached\n"
            "SER123\tdevice\n"
        )
        with patch("deploy_gemma_edge.run_cmd", return_value=_completed(banner_and_one)):
            self.assertEqual(dge.check_adb_device("adb", None, self.logger), "SER123")

        multiple = (
            "List of devices attached\n"
            "DEV1\tdevice\n"
            "DEV2\tdevice\n"
        )
        with patch("deploy_gemma_edge.run_cmd", return_value=_completed(multiple)):
            with self.assertRaisesRegex(RuntimeError, "Multiple devices connected"):
                dge.check_adb_device("adb", None, self.logger)
            self.assertEqual(dge.check_adb_device("adb", "DEV2", self.logger), "DEV2")

        unauth = (
            "List of devices attached\n"
            "DEVX\tunauthorized\n"
            "DEVY\toffline\n"
        )
        with patch("deploy_gemma_edge.run_cmd", return_value=_completed(unauth)):
            with self.assertRaisesRegex(RuntimeError, "DEVX=unauthorized"):
                dge.check_adb_device("adb", None, self.logger)
            with self.assertRaisesRegex(RuntimeError, "DEVY.*offline"):
                dge.check_adb_device("adb", "DEVY", self.logger)

    def test_parse_df_free_kb_variants(self) -> None:
        standard = (
            "Filesystem     1K-blocks    Used Available Use% Mounted on\n"
            "/dev/block/dm  117615804 42000000 75615804  36% /data\n"
        )
        self.assertEqual(dge.parse_df_free_kb(standard), 75615804)

        wrapped = (
            "Filesystem           1K-blocks   Used Available Use% Mounted on\n"
            "/dev/block/mapper/very-long-userdata-name\n"
            "                     50000000 10000000 40000000  20% /data\n"
        )
        self.assertEqual(dge.parse_df_free_kb(wrapped), 40000000)

        spaced_mount = (
            "Filesystem     1K-blocks Used Available Use% Mounted on\n"
            "/dev/block/dm  20000000 5000000 15000000 25% /storage/My Card\n"
        )
        self.assertEqual(dge.parse_df_free_kb(spaced_mount), 15000000)

        with self.assertRaisesRegex(RuntimeError, "Unexpected df output"):
            dge.parse_df_free_kb("header only\n")
        with self.assertRaisesRegex(RuntimeError, "Unexpected df output"):
            dge.parse_df_free_kb("header\ngarbage without percentage\n")

    def test_get_remote_free_kb_dry_run_and_create_dir(self) -> None:
        calls: list[list[str]] = []

        def fake_dry(cmd, logger, timeout=30):
            calls.append(cmd)
            if cmd[-1] == "/data/local/tmp/llm":
                return _completed(stderr="No such file or directory", returncode=1)
            return _completed(
                "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                "/dev/dm 100000 10000 90000 10% /data\n"
            )

        with patch("deploy_gemma_edge.run_cmd", side_effect=fake_dry):
            free = dge.get_remote_free_kb(
                "adb", "SER1", "/data/local/tmp/llm/", self.logger, create_dir=False
            )
        self.assertEqual(free, 90000)
        self.assertFalse(any("mkdir" in c for c in calls))
        self.assertEqual(calls[0][-1], "/data/local/tmp/llm")
        self.assertEqual(calls[1][-1], "/data/local/tmp")

        calls.clear()

        def fake_spaced(cmd, logger, timeout=30):
            calls.append(cmd)
            if "mkdir" in cmd:
                return _completed()
            return _completed(
                "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                "/dev/dm 100000 10000 88000 10% /data\n"
            )

        with patch("deploy_gemma_edge.run_cmd", side_effect=fake_spaced):
            free = dge.get_remote_free_kb(
                "adb", "SER1", "/data/local/tmp/my models/", self.logger, create_dir=True
            )
        self.assertEqual(free, 88000)
        self.assertEqual(calls[0][-1], "'/data/local/tmp/my models/'")
        self.assertEqual(calls[1][-1], "'/data/local/tmp/my models/'")

        with patch("deploy_gemma_edge.run_cmd", return_value=_completed(stderr="Read-only file system", returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "Failed to create remote directory"):
                dge.get_remote_free_kb(
                    "adb", "SER1", "/system/llm/", self.logger, create_dir=True
                )

    def test_get_remote_sha256_validation(self) -> None:
        valid_hex = "a" * 64
        with patch("deploy_gemma_edge.run_cmd", return_value=_completed(f"{valid_hex.upper()}  /data/local/tmp/llm/m.task\n")):
            self.assertEqual(
                dge.get_remote_sha256("adb", "SER1", "/data/local/tmp/llm/m.task", self.logger),
                valid_hex,
            )

        with patch("deploy_gemma_edge.run_cmd", return_value=_completed("not-a-valid-hash  /tmp/m.task\n")):
            with self.assertRaisesRegex(RuntimeError, "Unexpected sha256sum output"):
                dge.get_remote_sha256("adb", "SER1", "/data/local/tmp/llm/m.task", self.logger)

        with patch("deploy_gemma_edge.run_cmd", return_value=_completed(stderr="No such file", returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "Remote sha256sum failed"):
                dge.get_remote_sha256("adb", "SER1", "/data/local/tmp/llm/m.task", self.logger)

    def test_main_dry_run_and_log_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "gemma.litertlm"
            bundle.write_bytes(b"x" * 2048)
            log_file = Path(tmp) / "logs" / "deploy.log"
            calls: list[list[str]] = []

            def fake_run(cmd, logger, timeout=30):
                calls.append(cmd)
                if cmd[1:] == ["devices"]:
                    return _completed("List of devices attached\nSER1\tdevice\n")
                if "df" in cmd:
                    return _completed(
                        "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                        "/dev/dm 10000 1000 9000 10% /data\n"
                    )
                raise AssertionError(f"Unexpected command in dry-run: {cmd}")

            with patch("deploy_gemma_edge.shutil.which", return_value="/usr/bin/adb"), patch(
                "deploy_gemma_edge.run_cmd", side_effect=fake_run
            ):
                rc = dge.main(["--source", str(bundle), "--dry-run", "--log-file", str(log_file)])

            self.assertEqual(rc, 0)
            self.assertTrue(log_file.is_file())
            self.assertIn("Dry run complete", log_file.read_text(encoding="utf-8"))
            self.assertFalse(any("mkdir" in c or "push" in c for c in calls))

    def test_main_push_and_verify_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = b"m" * 4096
            digest = hashlib.sha256(payload).hexdigest()
            bundle = Path(tmp) / "gemma.task"
            bundle.write_bytes(payload)
            log_file = Path(tmp) / "deploy.log"
            seen: list[str] = []

            def fake_run(cmd, logger, timeout=30):
                if cmd[1:] == ["devices"]:
                    seen.append("devices")
                    return _completed("List of devices attached\nSER1\tdevice\n")
                if "mkdir" in cmd:
                    seen.append("mkdir")
                    return _completed()
                if "df" in cmd:
                    seen.append("df")
                    return _completed(
                        "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                        "/dev/dm 10000 1000 9000 10% /data\n"
                    )
                if "push" in cmd:
                    seen.append("push")
                    return _completed("1 file pushed")
                if "sha256sum" in cmd:
                    seen.append("sha256sum")
                    return _completed(f"{digest}  /data/local/tmp/llm/gemma.task\n")
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch("deploy_gemma_edge.shutil.which", return_value="/usr/bin/adb"), patch(
                "deploy_gemma_edge.run_cmd", side_effect=fake_run
            ):
                rc = dge.main(["--source", str(bundle), "--verify", "--log-file", str(log_file)])

            self.assertEqual(rc, 0)
            self.assertEqual(seen, ["devices", "mkdir", "df", "push", "sha256sum"])

    def test_main_verify_mismatch_returns_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "gemma.task"
            bundle.write_bytes(b"real-bytes" * 200)
            log_file = Path(tmp) / "deploy.log"

            def fake_run(cmd, logger, timeout=30):
                if cmd[1:] == ["devices"]:
                    return _completed("List of devices attached\nSER1\tdevice\n")
                if "mkdir" in cmd or "push" in cmd:
                    return _completed()
                if "df" in cmd:
                    return _completed(
                        "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                        "/dev/dm 10000 1000 9000 10% /data\n"
                    )
                if "sha256sum" in cmd:
                    return _completed(f"{'0' * 64}  /data/local/tmp/llm/gemma.task\n")
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch("deploy_gemma_edge.shutil.which", return_value="/usr/bin/adb"), patch(
                "deploy_gemma_edge.run_cmd", side_effect=fake_run
            ):
                rc = dge.main(["--source", str(bundle), "--verify", "--log-file", str(log_file)])

            self.assertEqual(rc, 1)
            self.assertIn("Checksum mismatch", log_file.read_text(encoding="utf-8"))

    def test_main_insufficient_space_skips_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 100 KB file needs ceil(100 * 1.1) = 110 KB free; offer 105 KB.
            bundle = Path(tmp) / "gemma.litertlm"
            bundle.write_bytes(b"a" * (100 * 1024))
            log_file = Path(tmp) / "deploy.log"
            pushed = False

            def fake_run(cmd, logger, timeout=30):
                nonlocal pushed
                if cmd[1:] == ["devices"]:
                    return _completed("List of devices attached\nSER1\tdevice\n")
                if "mkdir" in cmd:
                    return _completed()
                if "df" in cmd:
                    return _completed(
                        "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                        "/dev/dm 200 95 105 48% /data\n"
                    )
                if "push" in cmd:
                    pushed = True
                    return _completed()
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch("deploy_gemma_edge.shutil.which", return_value="/usr/bin/adb"), patch(
                "deploy_gemma_edge.run_cmd", side_effect=fake_run
            ):
                rc = dge.main(["--source", str(bundle), "--log-file", str(log_file)])

            self.assertEqual(rc, 1)
            self.assertFalse(pushed)
            self.assertIn("Insufficient space", log_file.read_text(encoding="utf-8"))

    def test_main_empty_source_file_returns_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "empty.litertlm"
            bundle.write_bytes(b"")
            log_file = Path(tmp) / "deploy.log"
            rc = dge.main(["--source", str(bundle), "--log-file", str(log_file)])
            self.assertEqual(rc, 1)
            self.assertIn("empty (0 bytes)", log_file.read_text(encoding="utf-8"))

    def test_main_push_timeout_returns_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "gemma.litertlm"
            bundle.write_bytes(b"z" * 4096)
            log_file = Path(tmp) / "deploy.log"

            def fake_subprocess_run(cmd, capture_output, text, check, timeout):
                if cmd[1:] == ["devices"]:
                    return _completed("List of devices attached\nSER1\tdevice\n")
                if "mkdir" in cmd:
                    return _completed()
                if "df" in cmd:
                    return _completed(
                        "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                        "/dev/dm 10000 1000 9000 10% /data\n"
                    )
                if "push" in cmd:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch("deploy_gemma_edge.shutil.which", return_value="/usr/bin/adb"), patch(
                "deploy_gemma_edge.subprocess.run", side_effect=fake_subprocess_run
            ):
                rc = dge.main(
                    ["--source", str(bundle), "--timeout", "12", "--log-file", str(log_file)]
                )

            self.assertEqual(rc, 1)
            self.assertIn("timed out after 12s", log_file.read_text(encoding="utf-8"))

    def test_main_push_failure_uses_stdout_when_stderr_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "gemma.litertlm"
            bundle.write_bytes(b"z" * 4096)
            log_file = Path(tmp) / "deploy.log"

            def fake_run(cmd, logger, timeout=30):
                if cmd[1:] == ["devices"]:
                    return _completed("List of devices attached\nSER1\tdevice\n")
                if "mkdir" in cmd:
                    return _completed()
                if "df" in cmd:
                    return _completed(
                        "Filesystem 1K-blocks Used Available Use% Mounted on\n"
                        "/dev/dm 10000 1000 9000 10% /data\n"
                    )
                if "push" in cmd:
                    return _completed(stdout="adb: error: failed to copy (No space left)", stderr="", returncode=1)
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch("deploy_gemma_edge.shutil.which", return_value="/usr/bin/adb"), patch(
                "deploy_gemma_edge.run_cmd", side_effect=fake_run
            ):
                rc = dge.main(["--source", str(bundle), "--log-file", str(log_file)])

            self.assertEqual(rc, 1)
            self.assertIn("failed to copy (No space left)", log_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

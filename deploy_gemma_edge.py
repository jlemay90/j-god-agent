#!/usr/bin/env python3
"""
Automate deployment of Gemma Edge / LiteRT-LM model weights to Android via ADB.

Usage:
    python deploy_gemma_edge.py \
        --source ./models/gemma-4-e2b.litertlm \
        --dest /data/local/tmp/llm/ \
        --verify
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import math
import re
import shlex
import shutil
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path, PurePosixPath

DEFAULT_DEST = "/data/local/tmp/llm/"
DEFAULT_CMD_TIMEOUT = 30
DEFAULT_TRANSFER_TIMEOUT = 1800
SPACE_HEADROOM_FACTOR = 1.1
KNOWN_MODEL_EXTENSIONS = {".litertlm", ".task", ".tflite", ".bin"}
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
USE_PCT_RE = re.compile(r"^\d+%$")


def close_logging(logger: logging.Logger) -> None:
    """Close and detach all handlers so log files are released cleanly."""
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def setup_logging(log_file: Path, verbose: bool) -> logging.Logger:
    logger = logging.getLogger("deploy_gemma_edge")
    close_logging(logger)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    logger.addHandler(console)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    return logger


def _cmd_error_detail(res: subprocess.CompletedProcess[str]) -> str:
    return (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"


def run_cmd(
    cmd: list[str],
    logger: logging.Logger,
    timeout: int = DEFAULT_CMD_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    logger.debug("Running: %s", " ".join(cmd))
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd)}") from exc


def validate_remote_dir(dest: str) -> str:
    """Validate and normalize an absolute POSIX destination directory on Android."""
    if not dest or not dest.strip():
        raise ValueError("Remote destination directory must not be empty.")
    if any(ord(ch) < 32 for ch in dest):
        raise ValueError("Remote destination directory contains invalid control characters.")
    if not dest.startswith("/"):
        raise ValueError(f"Remote destination must be an absolute POSIX path: {dest!r}")
    posix_path = PurePosixPath(dest)
    if ".." in posix_path.parts:
        raise ValueError(f"Remote destination must not contain '..' traversal: {dest!r}")
    normalized = posix_path.as_posix()
    return "/" if normalized == "/" else f"{normalized}/"


def validate_source_name(name: str) -> str:
    """Validate that a local bundle filename is safe as a remote POSIX basename."""
    if not name or not name.strip():
        raise ValueError("Source filename must not be empty.")
    if any(ord(ch) < 32 for ch in name):
        raise ValueError(f"Source filename contains invalid control characters: {name!r}")
    if "/" in name or "\\" in name:
        raise ValueError(f"Source filename must not contain path separators: {name!r}")
    return name


def compute_local_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_adb_device(adb: str, serial: str | None, logger: logging.Logger) -> str:
    res = run_cmd([adb, "devices"], logger)
    if res.returncode != 0:
        raise RuntimeError(f"adb devices failed: {_cmd_error_detail(res)}")

    lines = res.stdout.splitlines()
    header_idx: int | None = None
    for idx, line in enumerate(lines):
        if line.strip().lower().startswith("list of devices attached"):
            header_idx = idx
            break

    device_lines = lines[header_idx + 1 :] if header_idx is not None else lines[1:]

    ready: list[str] = []
    non_ready: dict[str, str] = {}
    for line in device_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("*"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        dev_serial, state = parts[0], parts[1]
        if state == "device":
            ready.append(dev_serial)
        else:
            non_ready[dev_serial] = state

    if serial:
        if serial in ready:
            return serial
        if serial in non_ready:
            raise RuntimeError(
                f"Device '{serial}' is '{non_ready[serial]}' (check USB debugging / cable)."
            )
        details = [f"ready={ready}"]
        if non_ready:
            details.append(f"non_ready={non_ready}")
        raise RuntimeError(f"Device '{serial}' not found. Connected: {', '.join(details)}")

    if not ready:
        if non_ready:
            states = ", ".join(f"{dev}={state}" for dev, state in non_ready.items())
            raise RuntimeError(
                f"No authorized Android device found via ADB. Non-ready devices: {states}"
            )
        raise RuntimeError("No authorized Android device found via ADB.")

    if len(ready) > 1:
        raise RuntimeError(
            f"Multiple devices connected ({ready}). Specify one with --serial."
        )
    return ready[0]


def adb_base(adb: str, serial: str) -> list[str]:
    return [adb, "-s", serial]


def parse_df_free_kb(output: str) -> int:
    """Parse available KB from Android toybox/POSIX `df -k` output."""
    lines = [ln for ln in output.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"Unexpected df output: {output!r}")

    tokens = " ".join(lines[1:]).split()
    for i in range(3, len(tokens)):
        if (
            USE_PCT_RE.match(tokens[i])
            and tokens[i - 3].isdigit()
            and tokens[i - 2].isdigit()
            and tokens[i - 1].isdigit()
        ):
            return int(tokens[i - 1])

    raise RuntimeError(f"Unexpected df output: {output!r}")


def get_remote_free_kb(
    adb: str,
    serial: str,
    remote_dir: str,
    logger: logging.Logger,
    *,
    create_dir: bool = True,
    timeout: int = DEFAULT_CMD_TIMEOUT,
) -> int:
    if create_dir:
        mk_res = run_cmd(
            adb_base(adb, serial) + ["shell", "mkdir", "-p", shlex.quote(remote_dir)],
            logger,
            timeout=timeout,
        )
        if mk_res.returncode != 0:
            raise RuntimeError(
                f"Failed to create remote directory {remote_dir}: {_cmd_error_detail(mk_res)}"
            )
        df_res = run_cmd(
            adb_base(adb, serial) + ["shell", "df", "-k", shlex.quote(remote_dir)],
            logger,
            timeout=timeout,
        )
        if df_res.returncode != 0:
            raise RuntimeError(
                f"Failed to check remote disk space: {_cmd_error_detail(df_res)}"
            )
        return parse_df_free_kb(df_res.stdout)

    # Non-mutating probe for --dry-run: fall back to existing parent directories.
    target = PurePosixPath(remote_dir)
    candidates = [target, *target.parents]
    last_error = "unknown error"
    for candidate in candidates:
        cand_str = candidate.as_posix()
        df_res = run_cmd(
            adb_base(adb, serial) + ["shell", "df", "-k", shlex.quote(cand_str)],
            logger,
            timeout=timeout,
        )
        if df_res.returncode == 0:
            return parse_df_free_kb(df_res.stdout)
        last_error = _cmd_error_detail(df_res)

    raise RuntimeError(f"Failed to check remote disk space: {last_error}")


def get_remote_sha256(
    adb: str,
    serial: str,
    remote_file: str,
    logger: logging.Logger,
    timeout: int = DEFAULT_TRANSFER_TIMEOUT,
) -> str:
    res = run_cmd(
        adb_base(adb, serial) + ["shell", "sha256sum", shlex.quote(remote_file)],
        logger,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Remote sha256sum failed: {_cmd_error_detail(res)}")
    tokens = res.stdout.strip().split()
    digest = tokens[0].lower() if tokens else ""
    if not SHA256_RE.match(digest):
        raise RuntimeError(f"Unexpected sha256sum output: {res.stdout!r}")
    return digest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deploy Gemma Edge / LiteRT-LM model weights to Android via ADB."
    )
    parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Local path to model bundle (.litertlm / .task)",
    )
    parser.add_argument(
        "--dest",
        default=DEFAULT_DEST,
        help=f"Target directory on device (default: {DEFAULT_DEST})",
    )
    parser.add_argument(
        "--serial",
        default=None,
        help="ADB device serial (optional if only 1 connected)",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify SHA-256 checksum after push",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run preflight checks without pushing",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TRANSFER_TIMEOUT,
        help=f"Timeout in seconds for push and checksum operations (default: {DEFAULT_TRANSFER_TIMEOUT})",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=Path("logs/deploy_gemma_edge.log"),
        help="Path to rotating log file",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging to console",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logger = setup_logging(args.log_file, args.verbose)

    try:
        if args.timeout <= 0:
            raise ValueError(f"--timeout must be a positive integer, got {args.timeout}.")

        # 1. Validate local model file and target path
        source: Path = args.source.expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(f"Model file not found: {source}")
        size_bytes = source.stat().st_size
        if size_bytes <= 0:
            raise ValueError(f"Model file is empty (0 bytes): {source}")
        if source.suffix.lower() not in KNOWN_MODEL_EXTENSIONS:
            logger.warning(
                "Unrecognized model extension %r (expected one of %s). Continuing.",
                source.suffix,
                ", ".join(sorted(KNOWN_MODEL_EXTENSIONS)),
            )

        dest_dir = validate_remote_dir(args.dest)
        source_name = validate_source_name(source.name)
        remote_file = f"{dest_dir}{source_name}"

        size_mb = size_bytes / (1024 * 1024)
        size_kb = math.ceil(size_bytes / 1024)
        required_kb = math.ceil(size_kb * SPACE_HEADROOM_FACTOR)
        logger.info("Model bundle: %s (%.1f MB)", source_name, size_mb)

        # 2. Check adb availability and device connection
        adb = shutil.which("adb")
        if not adb:
            raise RuntimeError("adb not found in PATH. Install Android Platform-Tools.")
        serial = check_adb_device(adb, args.serial, logger)
        logger.info("Target device: %s", serial)

        # 3. Check remote storage
        free_kb = get_remote_free_kb(
            adb,
            serial,
            dest_dir,
            logger,
            create_dir=not args.dry_run,
        )
        free_mb = free_kb / 1024
        logger.info("Remote free space at %s: %.1f MB", dest_dir, free_mb)
        if free_kb < required_kb:
            raise RuntimeError(
                f"Insufficient space on device: need ~{required_kb / 1024:.1f} MB, "
                f"have {free_mb:.1f} MB."
            )

        if args.dry_run:
            logger.info("Dry run complete. No files were pushed.")
            return 0

        # 4. Push weights
        logger.info("Pushing %s -> %s ...", source_name, remote_file)
        push_res = run_cmd(
            adb_base(adb, serial) + ["push", str(source), remote_file],
            logger,
            timeout=args.timeout,
        )
        if push_res.returncode != 0:
            raise RuntimeError(f"adb push failed: {_cmd_error_detail(push_res)}")
        logger.info("Push complete.")

        # 5. Optional SHA-256 verification
        if args.verify:
            logger.info("Verifying SHA-256 checksum...")
            local_hash = compute_local_sha256(source)
            remote_hash = get_remote_sha256(
                adb, serial, remote_file, logger, timeout=args.timeout
            )
            logger.debug("Local  SHA-256: %s", local_hash)
            logger.debug("Remote SHA-256: %s", remote_hash)
            if local_hash != remote_hash:
                raise RuntimeError(
                    f"Checksum mismatch! Local={local_hash} Remote={remote_hash}"
                )
            logger.info("Checksum verified OK.")

        logger.info("Deployment succeeded: %s", remote_file)
        return 0

    except Exception as exc:
        logger.error("Deployment failed: %s", exc)
        return 1
    finally:
        close_logging(logger)


if __name__ == "__main__":
    sys.exit(main())

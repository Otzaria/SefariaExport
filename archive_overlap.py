"""Portable archive overlap: stable-tree snapshots, tar input, and process cleanup."""
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time


def top_level():
    # GNU tar's --sort=name compares filename bytes, independently of locale.
    return sorted(os.listdir(b"exports"))


def snapshot():
    """Detect changes to exactly the top-level entries packed before the barrier.

    Nanosecond ctime also detects same-size rewrites with a restored mtime.
    Do not inspect the late trees: their creation/removal is expected here.
    """
    digest = hashlib.sha256()
    count = size = 0

    def visit(path):
        nonlocal count, size
        info = os.lstat(path)
        row = (os.fsdecode(path), info.st_dev, info.st_ino, info.st_mode,
               info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        digest.update(json.dumps(row, ensure_ascii=True).encode() + b"\n")
        if stat.S_ISREG(info.st_mode):
            count += 1
            size += info.st_size
        if stat.S_ISDIR(info.st_mode):
            for name in sorted(os.listdir(path)):
                visit(os.path.join(path, name))

    for name in top_level():
        if name <= b"json":
            visit(os.path.join(b"exports", name))
    return digest.hexdigest(), count, size


def stop_on_signal(signum, _frame):
    raise SystemExit(128 + signum)


def stream(final, command):
    """Drive tar and zstd together so either failure breaks the final barrier."""
    split = command.index("--compressor")
    tar = subprocess.Popen(command[:split], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    compressor = None
    try:
        compressor = subprocess.Popen(command[split + 1:], stdin=tar.stdout)
        tar.stdout.close()

        def failed():
            for child in (tar, compressor):
                code = child.poll()
                if code is not None and code != 0:
                    return code
            return None

        def send(names):
            tar.stdin.write(b"".join(b"./" + name + b"\0" for name in names))
            tar.stdin.flush()

        send(name for name in top_level() if name <= b"json")
        while not Path(final).exists():
            code = failed()
            if code is not None:
                return code
            if tar.poll() is not None or compressor.poll() is not None:
                return 1  # EOF before the final barrier is incomplete.
            time.sleep(0.2)
        send(name for name in top_level() if name > b"json")
        tar.stdin.close()
        while tar.poll() is None or compressor.poll() is None:
            code = failed()
            if code is not None:
                return code
            time.sleep(0.05)
        return failed() or 0
    except BrokenPipeError:
        return failed() or 1
    finally:
        for child in (tar, compressor):
            if child is None:
                continue
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        tar.stdout.close()
        try:
            tar.stdin.close()
        except BrokenPipeError:
            pass


def supervise(texts_final, command):
    """Own the archive's entire process group, including perf, tar and zstd."""
    child = None
    try:
        while not Path(texts_final).exists():
            time.sleep(0.2)
        os.nice(19)
        child = subprocess.Popen(command, start_new_session=True)
        return child.wait()
    finally:
        if child is not None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            # A grandchild may outlive the accounting wrapper. Escalate for
            # the whole group even when that wrapper has already exited.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()


def main():
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop_on_signal)
    mode, *args = sys.argv[1:]
    if mode == "snapshot":
        print(snapshot()[0])
        return 0
    if mode == "summary":
        print(*snapshot())
        return 0
    if mode == "stream":
        return stream(args[0], args[1:])
    if mode == "supervise":
        return supervise(args[0], args[1:])
    raise ValueError(f"unknown archive overlap mode: {mode}")


if __name__ == "__main__":
    status = main()
    sys.exit(128 - status if status < 0 else status)

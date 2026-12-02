"""Exercise Windows metadata publication and socket cancellation on the real host."""
from __future__ import annotations

import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import openai
import pytest

from looplab.core import atomicio, llm_streaming


pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires Win32 filesystem and Winsock")


def test_racing_strict_writers_flush_the_winning_parent(tmp_path, monkeypatch):
    directory = tmp_path / "new"
    race = threading.Barrier(2)
    real_move = atomicio._windows_move_write_through
    real_flush = atomicio.strict_fsync_parent
    flushed = []

    def move(source, destination, *, replace):
        if destination == directory:
            race.wait(timeout=5)
        real_move(source, destination, replace=replace)

    def flush(path):
        real_flush(path)
        flushed.append(path)

    monkeypatch.setattr(atomicio, "_windows_move_write_through", move)
    monkeypatch.setattr(atomicio, "strict_fsync_parent", flush)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(atomicio.strict_atomic_write_text, directory / name, name)
                for name in ("first", "second")]
        for job in jobs:
            job.result(timeout=10)

    assert directory in flushed
    assert {path.name: path.read_text() for path in directory.iterdir()} == {
        "first": "first", "second": "second",
    }
    assert list(tmp_path.iterdir()) == [directory]


def test_existing_directory_is_accepted_only_after_a_successful_flush(tmp_path):
    import ctypes
    from ctypes import wintypes

    directory = tmp_path / "claimed"
    directory.mkdir()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # A real directory handle sharing reads only prevents the publisher's GENERIC_WRITE open.
    handle = kernel.CreateFileW(str(tmp_path), 0x80000000, 1, None, 3, 0x02000000, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        with pytest.raises(PermissionError) as caught:
            atomicio._strict_publish_directory(directory)
        assert caught.value.winerror == 32  # ERROR_SHARING_VIOLATION
    finally:
        kernel.CloseHandle(handle)
    assert list(tmp_path.iterdir()) == [directory]
    atomicio._strict_publish_directory(directory)


def test_file_collision_fails_without_removing_stale_nonempty_or_fresh_staging(tmp_path):
    target = tmp_path / "parent"
    target.write_bytes(b"keep")
    empty = tmp_path / ".parent.aaaaaaaa.tmp"
    nonempty = tmp_path / ".parent.bbbbbbbb.tmp"
    fresh = tmp_path / ".parent.cccccccc.tmp"
    unrelated = tmp_path / ".parent.notes.tmp"
    for path in (empty, nonempty, fresh, unrelated):
        path.mkdir()
    (nonempty / "keep").touch()
    old = time.time() - 2 * atomicio._WINDOWS_STAGING_DIR_ABANDONED_S
    for path in (empty, nonempty, unrelated):
        os.utime(path, (old, old))

    with pytest.raises(FileExistsError):
        atomicio._strict_publish_directory(target)
    assert target.read_bytes() == b"keep"
    assert set(tmp_path.iterdir()) == {target, nonempty, fresh, unrelated}


def test_windows_directory_flush_surfaces_real_missing_parent(tmp_path):
    with pytest.raises(FileNotFoundError) as caught:
        atomicio.strict_fsync_parent(tmp_path / "missing" / "entry")
    assert caught.value.winerror in {2, 3}


def test_stale_staging_is_reclaimed_after_the_parent_has_been_published(tmp_path):
    directory = tmp_path / "parent"
    abandoned = tmp_path / ".parent.aaaaaaaa.tmp"
    directory.mkdir()
    abandoned.mkdir()
    old = time.time() - 2 * atomicio._WINDOWS_STAGING_DIR_ABANDONED_S
    os.utime(abandoned, (old, old))

    atomicio.strict_atomic_write_text(directory / "receipt", "durable")
    assert not abandoned.exists()
    assert (directory / "receipt").read_text() == "durable"


@pytest.mark.parametrize("timeout", [None, 5.0], ids=["blocking", "read-timeout"])
@pytest.mark.parametrize("idle_guard", [True, False], ids=["stream", "pool"])
def test_windows_httpx_silent_body_unblocks(idle_guard, timeout):
    idle_limit = 0.20
    reading = threading.Event()
    finished = threading.Event()
    outcome = []

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        addr, port = listener.getsockname()
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            def receive():
                try:
                    with client.stream("GET", f"http://{addr}:{port}/") as response:
                        class Body:
                            def __iter__(self):
                                return _mark_first_chunk(response.iter_raw(), reading)

                        body = Body()
                        body.response = response
                        iterator = (llm_streaming._stream_with_idle_guard(body, idle_limit)
                                    if idle_guard else body)
                        outcome.extend(iterator)
                except (openai.APITimeoutError, httpx.HTTPError, OSError) as exc:
                    outcome.append(exc)
                finally:
                    finished.set()

            drain = threading.Thread(target=receive, daemon=True)
            drain.start()
            with listener.accept()[0] as peer:
                peer.settimeout(3)
                peer.recv(4096)
                peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nhello")
                assert reading.wait(3)
                started = time.perf_counter()
                if not idle_guard:
                    assert llm_streaming._shutdown_pool_sockets(client) == 1
                assert finished.wait(idle_limit + 0.25 if idle_guard else 0.25)
                elapsed = time.perf_counter() - started
                print(f"{'idle guard' if idle_guard else 'pool shutdown'}: {elapsed * 1000:.1f} ms")
                assert outcome[0] == b"hello"
                expected = openai.APITimeoutError if idle_guard else httpx.HTTPError
                assert isinstance(outcome[1], expected)
            drain.join(3)


def _mark_first_chunk(chunks, reading):
    yield next(chunks)
    reading.set()
    yield from chunks


def test_windows_close_wakes_recv_when_shutdown_reports_not_connected():
    class SocketWithFailedShutdown(socket.socket):
        def shutdown(self, how):
            assert how == socket.SHUT_RDWR
            raise OSError(10057, "WSAENOTCONN")

    started = threading.Event()
    finished = threading.Event()

    with socket.socket() as listener, SocketWithFailedShutdown() as sock:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        sock.connect(listener.getsockname())
        with listener.accept()[0]:
            def receive():
                started.set()
                try:
                    sock.recv(1)
                except OSError:
                    pass
                finally:
                    finished.set()

            worker = threading.Thread(target=receive, daemon=True)
            worker.start()
            assert started.wait(1)
            assert not finished.wait(0.03)
            llm_streaming._unblock_on_winsock(sock)
            assert finished.wait(0.25)
            assert sock.fileno() == -1
            worker.join(1)

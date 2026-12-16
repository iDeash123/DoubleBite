import asyncio
import contextlib
import queue
import sys
import threading
from collections.abc import AsyncGenerator, Callable, Iterator
from typing import Any

from asgiref.sync import sync_to_async
from django.db import close_old_connections, connections

_KIND_ITEM = 0
_KIND_ERR = 1
_KIND_DONE = 2


def _resolve_views_attr(name: str, default: Callable[..., Any]) -> Callable[..., Any]:
    views_mod = sys.modules.get('support.views')
    if views_mod is not None:
        candidate = getattr(views_mod, name, None)
        if callable(candidate):
            return candidate
    return default


def close_non_atomic_connections() -> None:
    if not any(conn.in_atomic_block for conn in connections.all(initialized_only=True)):
        close_fn = _resolve_views_attr('close_old_connections', close_old_connections)
        close_fn()


def close_thread_connections() -> None:
    for conn in connections.all(initialized_only=True):
        if not conn.in_atomic_block:
            conn.close()


def iter_async_gen_new_loop(async_gen: AsyncGenerator[Any, None]) -> Iterator[Any]:
    loop = asyncio.new_event_loop()
    try:
        while True:
            try:
                item = loop.run_until_complete(async_gen.__anext__())
            except StopAsyncIteration:
                break
            yield item
    finally:
        close_fn = _resolve_views_attr(
            '_close_non_atomic_connections',
            close_non_atomic_connections,
        )
        try:
            aclose = getattr(async_gen, 'aclose', None)
            if callable(aclose):
                loop.run_until_complete(aclose())
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                try:
                    loop.run_until_complete(
                        sync_to_async(close_fn, thread_sensitive=True)()
                    )
                finally:
                    loop.close()
                    close_fn()


def iter_async_gen_threaded(async_gen: AsyncGenerator[Any, None]) -> Iterator[Any]:
    item_queue: queue.Queue[tuple[int, Any]] = queue.Queue(maxsize=16)
    stop_event = threading.Event()
    state: dict[str, Any] = {'loop': None, 'task': None, 'closing': False}

    def _put(entry: tuple[int, Any]) -> bool:
        while not stop_event.is_set():
            try:
                item_queue.put(entry, timeout=0.05)
                return True
            except queue.Full:
                continue
        return False

    def _worker() -> None:
        loop = asyncio.new_event_loop()
        state['loop'] = loop
        close_fn = _resolve_views_attr(
            '_close_non_atomic_connections',
            close_non_atomic_connections,
        )
        close_thread_fn = _resolve_views_attr(
            '_close_thread_connections',
            close_thread_connections,
        )

        async def _consume() -> None:
            finished_normally = False
            try:
                while not stop_event.is_set():
                    try:
                        item = await async_gen.__anext__()
                    except StopAsyncIteration:
                        finished_normally = True
                        break
                    if stop_event.is_set() or not _put((_KIND_ITEM, item)):
                        break
            except BaseException as exc:  # noqa: BLE001
                if not stop_event.is_set():
                    _put((_KIND_ERR, exc))
            finally:
                state['closing'] = True
                try:
                    aclose = getattr(async_gen, 'aclose', None)
                    if callable(aclose):
                        await aclose()
                except BaseException as close_exc:  # noqa: BLE001
                    if not stop_event.is_set() and finished_normally:
                        _put((_KIND_ERR, close_exc))
                        finished_normally = False
                if finished_normally and not stop_event.is_set():
                    _put((_KIND_DONE, None))

        try:
            task = loop.create_task(_consume())
            state['task'] = task
            loop.run_until_complete(task)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                try:
                    loop.run_until_complete(
                        sync_to_async(close_fn, thread_sensitive=True)()
                    )
                finally:
                    loop.close()
                    close_thread_fn()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        while True:
            kind, payload = item_queue.get()
            if kind == _KIND_DONE:
                break
            if kind == _KIND_ERR:
                raise payload
            yield payload
    finally:
        stop_event.set()
        while not item_queue.empty():
            with contextlib.suppress(queue.Empty):
                item_queue.get_nowait()
        worker_loop = state['loop']
        worker_task = state['task']
        if worker_loop is not None and worker_task is not None and not state['closing']:
            def _cancel_if_active() -> None:
                if not state['closing']:
                    worker_task.cancel()

            with contextlib.suppress(RuntimeError):
                worker_loop.call_soon_threadsafe(_cancel_if_active)
        thread.join(timeout=2.0)


def iter_async_gen_sync(async_gen: AsyncGenerator[Any, None]) -> Iterator[Any]:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        yield from iter_async_gen_new_loop(async_gen)
        return
    yield from iter_async_gen_threaded(async_gen)

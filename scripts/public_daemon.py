#!/usr/bin/env python3
"""Hosszú ideig futó nyilvános szolgáltatás a telefonos RSS-olvasóhoz.

Egy folyamatban:
  1) statikus HTTP szerver a public/ mappára (127.0.0.1:8000),
  2) Cloudflare quick tunnel (bin/cloudflared) ugyanerre a portra,
  3) a feedeket frissítő generáló hurok (Pipeline.run_forever_async).

Ha az alagút újraindul és új URL-t kap, a feedek/OPML automatikusan
átírásra kerülnek az új nyilvános címre.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import re
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.pipeline import Pipeline, format_result  # noqa: E402
from app.util import utcnow  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
HOST = "127.0.0.1"
CLOUDFLARED = ROOT / "bin" / "cloudflared"
LOGS = ROOT / "logs"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def log(msg: str) -> None:
    print(f"[{utcnow().isoformat(timespec='seconds')}] {msg}", flush=True)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        # csak a hibákat és a ritka kéréseket naplózzuk, ne teljen meg a log
        if args and str(args[1] if len(args) > 1 else "").startswith(("4", "5")):
            super().log_message(fmt, *args)


def start_http() -> http.server.ThreadingHTTPServer:
    public = ROOT / "public"
    if not public.exists():
        raise SystemExit(f"a public/ mappa nem létezik: {public}")
    handler = functools.partial(QuietHandler, directory=str(public))
    httpd = http.server.ThreadingHTTPServer((HOST, PORT), handler)
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    return httpd


async def launch_tunnel():
    """Cloudflared indítása; visszaadja (proc, url_event, url_container)."""
    logf = open(LOGS / "tunnel.log", "ab", buffering=0)
    proc = await asyncio.create_subprocess_exec(
        str(CLOUDFLARED),
        "tunnel",
        "--no-autoupdate",
        "--url",
        f"http://{HOST}:{PORT}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    state: dict = {"url": None}
    event = asyncio.Event()

    async def reader() -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            logf.write(line)
            if state["url"] is None:
                m = URL_RE.search(line.decode("utf-8", "replace"))
                if m:
                    state["url"] = m.group(0)
                    event.set()

    asyncio.create_task(reader())
    return proc, event, state, logf


async def generation_loop(pipe: Pipeline, public_url: str) -> None:
    (LOGS / "current_url.txt").write_text(public_url + "\n", encoding="utf-8")
    log(f"PUBLIKUS URL: {public_url}")
    log(f"Telefonos oldal: {public_url}/telefon.html")
    log(f"OPML: {public_url}/opml.xml")
    log(f"Egyetlen feed: {public_url}/all.xml")
    pipe.render_all()
    await pipe.run_forever_async(
        poll_seconds=60,
        progress=lambda r: log(format_result(r)) if format_result(r) else None,
    )


async def main() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    if not CLOUDFLARED.exists():
        raise SystemExit(f"hiányzik a cloudflared bináris: {CLOUDFLARED}")
    httpd = start_http()
    log(f"HTTP szerver: http://{HOST}:{PORT}/ (public: {ROOT / 'public'})")
    current = {"proc": None}
    try:
        while True:
            proc, event, state, logf = await launch_tunnel()
            current["proc"] = proc
            try:
                await asyncio.wait_for(event.wait(), timeout=45)
            except asyncio.TimeoutError:
                log("az alagút nem kapott URL-t 45 mp alatt, újraindítás")
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=10)
                except asyncio.TimeoutError:
                    proc.kill()
                logf.close()
                await asyncio.sleep(3)
                continue

            public_url = state["url"]
            pipe = Pipeline(
                ROOT,
                base_url=public_url + "/feeds",
                concurrency=8,
                per_host_interval=0.7,
            )
            gen_task = asyncio.create_task(generation_loop(pipe, public_url))
            exit_task = asyncio.create_task(proc.wait())
            try:
                done, _pending = await asyncio.wait(
                    {gen_task, exit_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if exit_task in done:
                    log("az alagút leállt – újraindítás, új URL-lel")
                else:
                    exc = gen_task.exception()
                    log(f"a generáló hurok leállt: {exc!r} – újraindítás")
            finally:
                if not gen_task.done():
                    gen_task.cancel()
                    try:
                        await gen_task
                    except (asyncio.CancelledError, Exception):
                        pass
                if not exit_task.done():
                    exit_task.cancel()
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=10)
                    except asyncio.TimeoutError:
                        proc.kill()
                pipe.close()
                logf.close()
                current["proc"] = None
            await asyncio.sleep(3)
    finally:
        p = current.get("proc")
        if p is not None and p.returncode is None:
            p.terminate()
        httpd.shutdown()


if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    main_task = loop.create_task(main())

    def _stop(*_a):
        main_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            pass
    try:
        loop.run_until_complete(main_task)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        loop.close()

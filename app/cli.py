from __future__ import annotations

import argparse
import asyncio
import functools
import http.server
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .doctor import DoctorReport, run_doctor
from .models import Source
from .pipeline import DEFAULT_BASE_URL, Pipeline, RunResult, format_result
from .registry import init_sources, load_sources
from .util import utcnow


def _root(args: argparse.Namespace) -> Path:
    return Path(args.root).resolve()


def cmd_init(args: argparse.Namespace) -> int:
    root = _root(args)
    links = Path(args.links) if args.links else None
    if links and not links.is_absolute():
        links = root / links
    stats = init_sources(root, links_path=links, prune=args.prune)
    print(
        f"linkek: {stats['links']} · új source: {stats['created']} · meglévő megtartva: {stats['kept']}"
        + (f" · törölve: {stats['pruned']}" if args.prune else "")
    )
    print(f"források: {root / 'sources'}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    root = _root(args)

    def progress(rep: DoctorReport) -> None:
        if args.quiet:
            return
        if rep.ok:
            if rep.feed_url:
                print(f"[feed] {rep.source_id}  <- {rep.feed_url}")
            else:
                print(f"[list] {rep.source_id}  ({rep.list_candidates} linkminta) {'; '.join(rep.notes)}")
        else:
            print(f"[HIBA] {rep.source_id}: {rep.error}")

    reports = run_doctor(
        root,
        only=args.only,
        concurrency=args.concurrency,
        per_host_interval=args.host_interval,
        respect_robots=not args.no_robots,
        progress=progress,
    )
    ok = [r for r in reports if r.ok]
    with_feed = [r for r in ok if r.feed_url]
    print(
        f"\nDoctor kész: {len(reports)} forrás · sikeres: {len(ok)} · natív feed: {len(with_feed)} · "
        f"lista-minta: {sum(1 for r in ok if not r.feed_url and r.list_candidates >= 3)} · "
        f"hiba: {len(reports) - len(ok)}"
    )
    print(f"riport: {root / 'reports' / 'doctor.md'} és doctor.json")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    root = _root(args)
    pipe = Pipeline(
        root,
        base_url=args.base_url,
        concurrency=args.concurrency,
        per_host_interval=args.host_interval,
        respect_robots=not args.no_robots,
    )
    progress = None if args.quiet else (lambda r: print(format_result(r), flush=True) if format_result(r) else None)
    try:
        if args.loop:
            print(f"Folyamatos mód: {args.poll} mp-enként ellenőrzés (Ctrl+C kilépés)", flush=True)
            try:
                asyncio.run(pipe.run_forever_async(poll_seconds=args.poll, progress=progress))
            except KeyboardInterrupt:
                print("\nLeállítva.")
            return 0
        results = pipe.run_all(
            only=args.only,
            due_only=args.due_only and not args.force,
            force=args.force or not args.due_only,
            max_new=args.max_new,
            progress=progress,
        )
    finally:
        pipe.close()
    done = [r for r in results if not r.skipped]
    errors = [r for r in done if not r.ok]
    new_total = sum(r.new_items for r in done if r.ok)
    fetched = sum(r.fetched_articles for r in done if r.ok)
    print(
        f"\nKész: {len(done)} forrás feldolgozva · {new_total} új item · {fetched} cikk letöltve · "
        f"{len(errors)} hiba · kihagyva (nem esedékes): {len(results) - len(done)}"
    )
    if errors:
        print("Hibás források:")
        for r in errors:
            print(f"  - {r.source_id}: {r.error}")
        return 1
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    root = _root(args)
    pipe = Pipeline(root, base_url=args.base_url)
    try:
        changed = pipe.render_all()
    finally:
        pipe.close()
    print(f"Újragenerálva. Változott feed fájlok: {changed}")
    return 0


def cmd_reextract(args: argparse.Namespace) -> int:
    root = _root(args)
    pipe = Pipeline(
        root,
        base_url=args.base_url,
        concurrency=args.concurrency,
        per_host_interval=args.host_interval,
        respect_robots=not args.no_robots,
    )
    progress = None if args.quiet else (lambda msg: print(msg, flush=True))
    try:
        stats = pipe.reextract_all(only=args.only, progress=progress)
    finally:
        pipe.close()
    print(
        f"Reextract kész: {stats['items']} item feldolgozva · frissítve: {stats['updated']} · "
        f"változatlan: {stats['same']} · törölve: {stats['deleted']} · megtartva: {stats['kept']} · "
        f"hiba: {stats['errors']}"
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    root = _root(args)
    pipe = Pipeline(root, base_url=args.base_url)
    try:
        sources = load_sources(root / "sources")
        states = pipe.store.all_states()
    finally:
        pipe.close()
    print(f"{'id':45} {'mód':5} {'státusz':8} {'db':>5} {'utolsó siker':16}  hiba")
    for s in sources:
        st = states.get(s.id) or {}
        print(
            f"{s.id[:45]:45} {s.effective_mode:5} {(st.get('last_status') or '-'):8} "
            f"{st.get('total_items') or 0:>5} {(st.get('last_success_at') or '')[:16].replace('T', ' '):16}  "
            f"{(st.get('last_error') or '')[:60]}"
        )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    root = _root(args)
    public = root / "public"
    if not public.exists():
        print("A public/ még nem létezik – előbb futtass `rssgen render` vagy `rssgen run` parancsot.")
        return 1
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(public))
    bind_host = args.host or "127.0.0.1"
    httpd = http.server.ThreadingHTTPServer((bind_host, args.port), handler)
    shown = "127.0.0.1" if bind_host in ("0.0.0.0", "::") else bind_host
    print(f"Statikus szerver: http://{shown}:{args.port}/  (public: {public})")
    print(f"Index: http://{shown}:{args.port}/index.html · OPML: http://{shown}:{args.port}/opml.xml")
    if bind_host in ("0.0.0.0", "::"):
        print("Hálózati elérés: a gép LAN IP-jével (pl. http://192.168.x.x:%d/opml.xml)" % args.port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nLeállítva.")
    finally:
        httpd.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rssgen",
        description="Linkek -> automatikus, veszteségmentes RSS feedek (hibrid: natív feed + listaoldal-kinyerés).",
    )
    p.add_argument("--version", action="version", version=f"rssgen {__version__}")
    p.add_argument("--root", default=".", help="projekt gyökérkönyvtár (alapértelmezés: aktuális mappa)")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="a feedek publikus URL-jei alá (pl. https://rss.example.com/feeds)")
    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("init", help="linkek.md -> sources/*.yaml")
    sp.add_argument("--links", default="linkek.md", help="a linkeket tartalmazó markdown fájl")
    sp.add_argument("--prune", action="store_true", help="a linkekből eltűnt források törlése")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("doctor", help="a linkek feltérképezése: natív feed / JSON-LD / listaoldal-minta")
    sp.add_argument("--only", nargs="*", help="csak ezek a források (slug minta, pl. 'diningguide*')")
    sp.add_argument("--concurrency", type=int, default=6)
    sp.add_argument("--host-interval", type=float, default=1.0, help="két kérés közti minimum mp egy domainen")
    sp.add_argument("--no-robots", action="store_true")
    sp.add_argument("--quiet", action="store_true")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("run", help="források feldolgozása és a feedek legenerálása")
    sp.add_argument("--only", nargs="*", help="csak ezek a források (slug vagy cím minta)")
    sp.add_argument("--due-only", action="store_true", help="csak a most esedékes források")
    sp.add_argument("--force", action="store_true", help="minden kiválasztott forrás most fusson (alapértelmezés)")
    sp.add_argument("--max-new", type=int, default=None, help="forrásonkénti új item limit felülbírálása")
    sp.add_argument("--loop", action="store_true", help="folyamatos démon mód")
    sp.add_argument("--poll", type=int, default=30, help="démon módban az esedékesség ellenőrzésének gyakorisága mp-ben")
    sp.add_argument("--concurrency", type=int, default=8)
    sp.add_argument("--host-interval", type=float, default=1.0)
    sp.add_argument("--no-robots", action="store_true")
    sp.add_argument("--quiet", action="store_true")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("render", help="feedek + opml.xml + status újragenerálása a DB-ből")
    sp.set_defaults(func=cmd_render)

    sp = sub.add_parser("reextract", help="minden tárolt item újraletöltése és újrakinyerése a cikkoldalakról")
    sp.add_argument("--only", nargs="*", help="csak ezek a források (slug vagy cím minta)")
    sp.add_argument("--concurrency", type=int, default=8)
    sp.add_argument("--host-interval", type=float, default=0.7)
    sp.add_argument("--no-robots", action="store_true")
    sp.add_argument("--quiet", action="store_true")
    sp.set_defaults(func=cmd_reextract)

    sp = sub.add_parser("status", help="források állapota")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("serve", help="a public/ statikus kiszolgálása (helyi olvasóhoz)")
    sp.add_argument("--port", type=int, default=8000)
    sp.add_argument("--host", default="127.0.0.1", help="kötési cím; 0.0.0.0 = a helyi hálózatról is elérhető")
    sp.set_defaults(func=cmd_serve)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

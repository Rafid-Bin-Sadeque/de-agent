"""Orchestrate runner -> .dea/snapshots/<ts>/<source>.json + platform/<source>.md (M1a section 7)."""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from de_agent.collectors import get_collector
from de_agent.config import Config
from de_agent.render import HEADER, render_pages, signals_for
from de_agent.routines import RoutineStore, referenced_hashes, routine_settings
from de_agent.runner import result_status, run_sources

SNAP_RE = re.compile(r"^\d{8}T\d{6}Z$")
# sections that describe definitions, not the moment: when one errors, the last good copy is carried forward (marked
# meta.carried_from) instead of vanishing from the snapshot. Runtime sections (locks, long queries) are never carried.
CARRY_SECTIONS = ("routines",)
CARRY_META = {"routines": ("routine_view_bodies_skipped", "routines_mv_unavailable", "routines_mv_bodies_missing")}


@dataclass
class SnapshotOutcome:
    snapshot_id: str
    results: list[dict[str, Any]]
    failed: list[str] = field(default_factory=list)


def snapshots_dir(hub: Path) -> Path:
    return hub / ".dea" / "snapshots"


def list_snapshots(hub: Path) -> list[str]:
    d = snapshots_dir(hub)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir() and SNAP_RE.match(p.name))


def load_result(hub: Path, snapshot_id: str, source: str) -> dict[str, Any] | None:
    p = snapshots_dir(hub) / snapshot_id / f"{source}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _page_generated(path: Path) -> str | None:
    try:
        head = path.read_text(encoding="utf-8")[:600]
    except OSError:
        return None
    m = re.search(r"^generated:\s*(\S+)", head, re.M)
    return m.group(1) if m else None


def _write_index(hub: Path, cfg: Config, snaps: list[str]) -> None:
    rows = []
    for s in (x for x in cfg.sources if not x.writable):
        latest: dict[str, Any] | None = None
        for sid in reversed(snaps):
            latest = load_result(hub, sid, s.name)
            if latest:
                break
        page = hub / "platform" / f"{s.name}.md"
        good = _page_generated(page)
        if latest is None:
            rows.append(f"| {s.name} | {s.type} | never run | - | - | - |")
            continue
        status = result_status(latest)
        shown = latest["collected_at"] if status != "failed" else f"last good {good or 'never'}"
        link = f"[{s.name}]({s.name}.md)" if page.exists() else "-"
        rows.append(f"| {s.name} | {s.type} | {status} | {shown} | {len(signals_for(latest))} | {link} |")
    text = "\n".join([
        "---", "type: platform-index", "---", "", f"<!-- {HEADER} -->", "# Platform snapshot index", "",
        "| source | type | status | generated | signals | page |", "|---|---|---|---|---|---|", *rows, "",
    ])
    _write_atomic(hub / "platform" / "index.md", text)


def _errored_sections(result: dict[str, Any]) -> set[str]:
    """Section names an error line is about: `routines: ...`, `cluster.aws: ...`, a pack's `sec[item]: ...`."""
    out: set[str] = set()
    for e in result.get("errors") or []:
        head = str(e).split(":", 1)[0].strip()
        out.add(re.split(r"[\[.]", head, maxsplit=1)[0])
    return out


def _carry_forward(hub: Path, snaps: list[str], result: dict[str, Any]) -> None:
    """A CARRY_SECTIONS section that errored this run takes the last good snapshot's copy (in place), marked
    `data.meta.carried_from[<section>] = <snapshot id it was collected in>`. The error line stays: status is partial."""
    data = result.get("data") or {}
    if result_status(result) == "failed":
        return  # nothing to fix: a failed result is skipped by every reader and keeps the last good page
    for sec in (s for s in CARRY_SECTIONS if s in _errored_sections(result) and data.get(s) is None):
        for psid in reversed(snaps):
            pr = load_result(hub, psid, result["source"])
            pdata = (pr or {}).get("data") or {}
            if not pr or result_status(pr) == "failed" or pdata.get(sec) is None:
                continue
            pmeta = pdata.get("meta") or {}
            meta = data.setdefault("meta", {})
            data[sec] = pdata[sec]
            meta.setdefault("carried_from", {})[sec] = (pmeta.get("carried_from") or {}).get(sec, psid)
            for k in CARRY_META.get(sec, ()):
                if k in pmeta and k not in meta:
                    meta[k] = pmeta[k]
            break


def _write_pages(plat: Path, source: str, pages: dict[str, str], prune_routines: bool = True) -> None:
    """Write a source's page(s); a split AWS page lives in platform/<source>/, routine pages in platform/<source>/routines/,
    and leftovers of an earlier layout go. `prune_routines=False` (the routines section is missing, e.g. it errored)
    keeps every existing routine page: no routine list is not an empty routine list."""
    for rel, text in pages.items():
        (plat / rel).parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(plat / rel, text)
    sub = plat / source
    if sub.is_dir():
        for p in sorted(sub.glob("*.md")):
            if f"{source}/{p.name}" not in pages:
                p.unlink()
        rdir = sub / "routines"
        if prune_routines and rdir.is_dir():
            for p in sorted(rdir.glob("*.md")):
                if f"{source}/routines/{p.name}" not in pages:
                    p.unlink()
            if not any(rdir.iterdir()):
                rdir.rmdir()
        if not any(sub.iterdir()):
            sub.rmdir()


def _prune(hub: Path, keep: int) -> None:
    snaps = list_snapshots(hub)
    for sid in snaps[:-keep] if len(snaps) > keep else []:
        shutil.rmtree(snapshots_dir(hub) / sid, ignore_errors=True)
    store = RoutineStore(hub)
    if store.root.is_dir():  # bodies no retained snapshot references go with the snapshots that pointed at them
        kept = [r for sid in list_snapshots(hub) for p in sorted((snapshots_dir(hub) / sid).glob("*.json"))
                if (r := load_result(hub, sid, p.stem))]
        store.prune(referenced_hashes(kept))


def take_snapshot(
    hub: Path,
    cfg: Config,
    only: list[str] | None = None,
    do_render: bool = True,
    query_fn: Callable[..., list[dict[str, Any]]] | None = None,
    now: datetime | None = None,
    deep: bool = False,
) -> SnapshotOutcome:
    chosen = [cfg.source(n) for n in only] if only else [s for s in cfg.sources if not s.writable]
    priors: dict[str, dict[str, Any]] = {}
    if not deep:  # latest usable result per source: collectors may reuse their heavy sections from it
        snaps = list_snapshots(hub)
        for s in chosen:
            good: list[dict[str, Any]] = []
            merge = getattr(get_collector(s.type), "best_prior", None)
            for sid in reversed(snaps):
                r = load_result(hub, sid, s.name)
                if r and result_status(r) != "failed":
                    good.append(r)
                    if merge is None:
                        break
            if good:
                priors[s.name] = merge(good) if merge else good[0]
    results = run_sources(chosen, query_fn=query_fn, priors=priors, deep=deep,
                         routine_store=RoutineStore(hub))

    snaps_before = list_snapshots(hub)
    for r in results:
        _carry_forward(hub, snaps_before, r)
    now = now or datetime.now(timezone.utc)
    sid = now.strftime("%Y%m%dT%H%M%SZ")
    while (snapshots_dir(hub) / sid).exists():  # two runs in one second must not collide
        now += timedelta(seconds=1)
        sid = now.strftime("%Y%m%dT%H%M%SZ")
    sdir = snapshots_dir(hub) / sid
    sdir.mkdir(parents=True)
    plat = hub / "platform"
    plat.mkdir(exist_ok=True)

    routine_store = RoutineStore(hub)
    prev_results: dict[str, dict[str, Any]] = {}
    edges_doc: dict[str, Any] | None = None
    if do_render:
        for r in results:
            if (r.get("data") or {}).get("routines") is not None:
                for psid in reversed(snaps_before):
                    pr = load_result(hub, psid, r["source"])
                    if pr and result_status(pr) != "failed" and (pr.get("data") or {}).get("routines") is not None:
                        prev_results[r["source"]] = pr
                        break
        if prev_results or any((r.get("data") or {}).get("routines") is not None for r in results):
            try:  # callers of a routine come from the last `dea scan`
                edges_doc = json.loads((hub / "catalog" / "edges.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                edges_doc = None
    failed: list[str] = []
    for r in results:
        (sdir / f"{r['source']}.json").write_text(
            json.dumps(r, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        status = result_status(r)
        if status == "failed":
            failed.append(r["source"])  # keep the last good platform page; never overwrite it with an error
        elif do_render:
            rows = (r.get("data") or {}).get("routines")
            # prune routine pages only on a real list, or when routines are switched off for the source and did not error
            prune = isinstance(rows, list) or (
                not routine_settings(cfg.source(r["source"]).options)["enabled"] and "routines" not in _errored_sections(r))
            _write_pages(plat, r["source"], render_pages(
                r, prior=prev_results.get(r["source"]), store=routine_store, edges=edges_doc), prune_routines=prune)
    if do_render:
        _write_index(hub, cfg, list_snapshots(hub))
        try:
            from de_agent.find import FindIndex

            FindIndex(hub).refresh()
        except Exception:  # indexing must never fail a snapshot
            pass
    _prune(hub, cfg.hub.retention)
    return SnapshotOutcome(sid, results, failed)

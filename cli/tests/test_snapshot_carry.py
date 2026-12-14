"""v0.3.4: an errored section never wipes routine pages or drops routines from the snapshot JSON."""
import json
import shutil
from datetime import datetime, timedelta, timezone

from de_agent.collectors.base import CollectorError
from de_agent.config import load_config
from de_agent.diff import build_diff
from de_agent.scanners.run import routine_sources
from de_agent.snapshot import _write_pages, load_result, snapshots_dir, take_snapshot

CFG = """
sources:
  - name: warehouse
    type: postgres
    conn: {dbname: shop, user: ro}
"""
T0 = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)
TIMEOUT = "canceling statement due to statement timeout"
SERVER = {"version": "PostgreSQL 16.1", "uptime_s": 100, "max_connections": 100, "connections_total": 2,
          "connections": {"idle": 2}, "cache_hit_pct": 99.0, "oldest_xid_age": 100}


def _row(schema, name):
    d = f"CREATE OR REPLACE PROCEDURE {schema}.{name}()\n LANGUAGE plpgsql\nAS $procedure$\nbegin\n  null;\nend;\n$procedure$"
    return {"schema": schema, "name": name, "kind": "procedure", "args": "()", "language": "plpgsql", "returns": "",
            "owner": "o", "definition": d}


ROWS = [_row("etl", n) for n in ("load_a", "load_b", "load_c")]


def make_hub(tmp_path, cfg=CFG):
    hub = tmp_path / "hub"
    (hub / "platform").mkdir(parents=True)
    (hub / "de-agent.yaml").write_text(cfg)
    return hub, load_config(hub / "de-agent.yaml")


def q(routines=ROWS, routines_error=None, blocking_error=None):
    def fn(conn, sql, exec_target, timeout_s):
        if "pg_get_functiondef" in sql:
            if routines_error:
                raise CollectorError(routines_error)
            return routines
        if blocking_error and "pg_blocking_pids" in sql:
            raise CollectorError(blocking_error)
        return [SERVER] if "version()" in sql else []
    return fn


def snap(hub, cfg, i, **kw):
    return take_snapshot(hub, cfg, query_fn=q(**kw), now=T0 + timedelta(hours=i))


def rdir(hub):
    return hub / "platform" / "warehouse" / "routines"


def test_errored_routines_are_carried_forward_and_pages_kept(tmp_path):
    hub, cfg = make_hub(tmp_path)
    good = snap(hub, cfg, 0)
    pages = sorted(p.name for p in rdir(hub).glob("*.md"))
    assert len(pages) == 3

    bad = snap(hub, cfg, 1, routines_error=TIMEOUT)
    r = load_result(hub, bad.snapshot_id, "warehouse")
    assert r["errors"] == [f"routines: {TIMEOUT}"]  # the failure is still reported
    assert [x["name"] for x in r["data"]["routines"]] == ["load_a", "load_b", "load_c"]
    assert r["data"]["meta"]["carried_from"] == {"routines": good.snapshot_id}
    assert sorted(p.name for p in rdir(hub).glob("*.md")) == pages

    main = (hub / "platform" / "warehouse.md").read_text()
    assert "## Carried forward" in main and f"- routines: from snapshot {good.snapshot_id}" in main
    page = next(rdir(hub).glob("*.md")).read_text()
    assert f"carried_from: {good.snapshot_id}" in page.split("---")[1]


def test_a_second_failure_still_points_at_the_snapshot_that_collected_the_rows(tmp_path):
    hub, cfg = make_hub(tmp_path)
    good = snap(hub, cfg, 0)
    snap(hub, cfg, 1, routines_error=TIMEOUT)
    third = snap(hub, cfg, 2, routines_error=TIMEOUT)
    r = load_result(hub, third.snapshot_id, "warehouse")
    assert r["data"]["meta"]["carried_from"] == {"routines": good.snapshot_id}
    assert len(r["data"]["routines"]) == 3


def test_recovery_drops_the_carried_marker(tmp_path):
    hub, cfg = make_hub(tmp_path)
    snap(hub, cfg, 0)
    snap(hub, cfg, 1, routines_error=TIMEOUT)
    ok = snap(hub, cfg, 2)
    r = load_result(hub, ok.snapshot_id, "warehouse")
    assert "carried_from" not in r["data"]["meta"] and not r["errors"]
    page = next(rdir(hub).glob("*.md")).read_text()
    assert "carried_from" not in page
    assert "## Carried forward" not in (hub / "platform" / "warehouse.md").read_text()


def test_readers_keep_the_procs_through_a_failed_routines_section(tmp_path):
    hub, cfg = make_hub(tmp_path)
    snap(hub, cfg, 0)
    bad = snap(hub, cfg, 1, routines_error=TIMEOUT)
    rs = routine_sources(hub, cfg)
    assert rs and rs[0]["snapshot_id"] == bad.snapshot_id and len(rs[0]["rows"]) == 3
    d = build_diff(hub, "warehouse")["sources"]["warehouse"]
    assert "routines" not in json.dumps(d.get("lists") or {})  # no "3 routines removed" ghost diff


def test_errored_routines_with_no_good_snapshot_keep_existing_pages(tmp_path):
    hub, cfg = make_hub(tmp_path)
    snap(hub, cfg, 0)
    shutil.rmtree(snapshots_dir(hub))  # pages exist, but no snapshot to carry from
    bad = snap(hub, cfg, 1, routines_error=TIMEOUT)
    r = load_result(hub, bad.snapshot_id, "warehouse")
    assert r["data"].get("routines") is None and "carried_from" not in r["data"]["meta"]
    assert len(list(rdir(hub).glob("*.md"))) == 3


def test_an_empty_routine_list_removes_the_pages(tmp_path):
    hub, cfg = make_hub(tmp_path)
    snap(hub, cfg, 0)
    snap(hub, cfg, 1, routines=[])
    assert not rdir(hub).exists()


def test_routines_switched_off_removes_the_pages(tmp_path):
    hub, cfg = make_hub(tmp_path)
    snap(hub, cfg, 0)
    (hub / "de-agent.yaml").write_text(CFG + "    options: {routines: false}\n")
    snap(hub, load_config(hub / "de-agent.yaml"), 1)
    assert not rdir(hub).exists()


def test_runtime_sections_are_never_carried(tmp_path):
    hub, cfg = make_hub(tmp_path)
    snap(hub, cfg, 0)
    bad = snap(hub, cfg, 1, blocking_error=TIMEOUT)
    r = load_result(hub, bad.snapshot_id, "warehouse")
    assert "blocking" not in r["data"] and "carried_from" not in r["data"]["meta"]
    assert len(r["data"]["routines"]) == 3


def test_write_pages_prune_flag(tmp_path):
    plat = tmp_path / "platform"
    (plat / "src" / "routines").mkdir(parents=True)
    (plat / "src" / "routines" / "etl.load_a.md").write_text("x")
    _write_pages(plat, "src", {"src.md": "page"}, prune_routines=False)
    assert (plat / "src" / "routines" / "etl.load_a.md").exists()
    _write_pages(plat, "src", {"src.md": "page"})
    assert not (plat / "src").exists()

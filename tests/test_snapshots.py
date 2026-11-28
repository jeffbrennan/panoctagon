from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import duckdb
import pytest
from sqlalchemy import text

from panoctagon.api.database import dispose_cached_engines, get_read_engine
from panoctagon.api.snapshots import publish_snapshot
from tests.dashboard_seed import seed_dashboard


def test_publish_checkpoints_and_keeps_previous_revision_after_failure(tmp_path: Path):
    working = tmp_path / 'working.duckdb'
    seed_dashboard(working)
    directory = tmp_path / 'published'
    first = publish_snapshot(working, directory)
    with duckdb.connect(str(working)) as db:
        db.execute("insert into ufc_events values ('new', 'New', '2099-01-02', 'City', '2025')")
    second = publish_snapshot(working, directory)
    assert first['revision'] != second['revision']
    with duckdb.connect(str(directory / first['file']), read_only=True) as db:
        assert db.execute('select count(*) from ufc_events').fetchone()[0] == 2
    with duckdb.connect(str(directory / second['file']), read_only=True) as db:
        assert db.execute('select count(*) from ufc_events').fetchone()[0] == 3
    with duckdb.connect(str(working)) as db:
        db.execute('drop table ufc_events')
    with pytest.raises(duckdb.CatalogException):
        publish_snapshot(working, directory)
    assert json.loads((directory / 'manifest.json').read_text()) == second
    assert len(list(directory.glob('*.duckdb'))) == 2


def test_api_switches_revisions_and_isolates_cached_metadata(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from panoctagon.api import analytics
    from panoctagon.api.server import app

    working = tmp_path / 'working.duckdb'
    directory = tmp_path / 'published'
    seed_dashboard(working)
    first = publish_snapshot(working, directory)
    monkeypatch.setenv('PANOCTAGON_API_SNAPSHOT_DIR', str(directory))
    analytics._cached_rows.cache_clear()
    clock = [100.0]
    monkeypatch.setattr(analytics.time, 'monotonic', lambda: clock[0])
    with TestClient(app) as client:
        assert client.get('/metadata').json()['revision'] == first['revision']
        misses_after_first = analytics._cached_rows.cache_info().misses
        clock[0] += 600.0  # advance past legacy 120 s rollover bucket
        assert client.get('/metadata').json()['fighters'] == 3
        assert analytics._cached_rows.cache_info().misses == misses_after_first
        with duckdb.connect(str(working)) as db:
            db.execute("insert into ufc_fighters values ('delta', 'D', 'Delta', null, null, null, null, null, 70, 70, null)")
        second = publish_snapshot(working, directory)
        metadata = client.get('/metadata').json()
        assert metadata['revision'] == second['revision']
        assert metadata['fighters'] == 4
        (directory / 'manifest.json').write_text(json.dumps(first))
        metadata = client.get('/metadata').json()
        assert metadata['revision'] == first['revision']
        assert metadata['fighters'] == 3


def test_snapshot_readers_are_isolated_from_a_separate_working_writer(tmp_path: Path, monkeypatch):
    import subprocess
    import sys

    working = tmp_path / 'working.duckdb'
    directory = tmp_path / 'published'
    seed_dashboard(working)
    snapshot = publish_snapshot(working, directory)
    script = """
import duckdb, sys
with duckdb.connect(sys.argv[1]) as db:
    db.execute("insert into ufc_events values ('new', 'New', '2099-01-02', 'City', '2025')")
    print('writing', flush=True)
    input()
"""
    from fastapi.testclient import TestClient
    from panoctagon.api.server import app
    monkeypatch.setenv('PANOCTAGON_API_SNAPSHOT_DIR', str(directory))
    process = subprocess.Popen([sys.executable, '-c', script, str(working)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'writing'
        with TestClient(app) as client:
            for _ in range(3):
                response = client.get('/metadata')
                assert response.status_code == 200
                assert response.json()['revision'] == snapshot['revision']
            with duckdb.connect(str(directory / snapshot['file']), read_only=True) as db:
                assert db.execute('select count(*) from ufc_events').fetchone()[0] == 2
    finally:
        process.communicate('\n', timeout=10)
    assert process.returncode == 0


def test_concurrent_read_connections_apply_duckdb_config_without_mutation(tmp_path: Path, monkeypatch):
    database = tmp_path / 'concurrent.duckdb'
    seed_dashboard(database)
    monkeypatch.delenv('PANOCTAGON_API_SNAPSHOT_DIR', raising=False)
    monkeypatch.setenv('PANOCTAGON_API_DATABASE', str(database))
    dispose_cached_engines()
    try:
        engine = get_read_engine()

        def query_once(_: int) -> tuple[int, int]:
            with engine.connect() as conn:
                count = conn.execute(text('select count(*) from ufc_events')).scalar_one()
                threads = conn.execute(text("select current_setting('threads')")).scalar_one()
                return int(count), int(threads)

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(query_once, range(24)))
        assert results == [(2, 2)] * 24
    finally:
        dispose_cached_engines()


def test_read_only_snapshot_directory_spills_to_writable_temp_directory(tmp_path: Path, monkeypatch):
    working = tmp_path / 'working.duckdb'
    directory = tmp_path / 'published'
    temp_dir = tmp_path / 'duckdb_spill'
    seed_dashboard(working)
    publish_snapshot(working, directory)
    directory.chmod(0o555)
    monkeypatch.setenv('PANOCTAGON_API_SNAPSHOT_DIR', str(directory))
    monkeypatch.setenv('PANOCTAGON_DUCKDB_MEMORY_LIMIT', '48MB')
    monkeypatch.setenv('PANOCTAGON_DUCKDB_TEMP_DIR', str(temp_dir))
    dispose_cached_engines()
    try:
        engine = get_read_engine()
        with engine.connect() as conn:
            configured = conn.execute(text("select current_setting('temp_directory')")).scalar_one()
            assert Path(configured).resolve() == temp_dir.resolve()
            # Force a window-function spill past the 48MB memory limit while the snapshot
            # directory itself is read-only.
            total, _ = conn.execute(
                text(
                    'with base as ('
                    '  select i, i % 17 as grp, md5(cast(i as varchar)) as pad'
                    '  from range(300000) t(i)'
                    '), ranked as ('
                    '  select i, pad, row_number() over (partition by grp order by pad, i desc) as rn'
                    '  from base'
                    ')'
                    'select count(*), sum(rn) from ranked'
                )
            ).one()
            assert total == 300000
    finally:
        dispose_cached_engines()
        directory.chmod(0o755)

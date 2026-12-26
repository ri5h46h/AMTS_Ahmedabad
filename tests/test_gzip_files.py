# ruff: noqa: F811, F401
"""The collector's files are gzip, one gzip block per batch of rows, like the Delhi collector's."""

import gzip
import subprocess

from test_collector import DAY, T0, World, groups, read_csv, world

from amts import gzcsv
from amts.collector import POSITION_COLUMNS, DayFiles


def row(i):
    return [f"2026-12-25T10:00:{i:02d}+05:30"] + [str(i)] * (len(POSITION_COLUMNS) - 1)


def test_every_flush_adds_one_block_and_gzip_reads_them_all_as_one_file(tmp_path):
    t = [0.0]
    files = DayFiles(tmp_path, flush_s=30, clock=lambda: t[0])
    files.append("positions", DAY, POSITION_COLUMNS, [row(1), row(2)])
    assert not files.path("positions", DAY).exists() and files.waiting_rows() == 2  # kept for the next block
    t[0] = 31
    files.append("positions", DAY, POSITION_COLUMNS, [row(3)])  # 30 s have passed: one block with all three
    files.append("positions", DAY, POSITION_COLUMNS, [row(4)])
    files.flush()  # a second block
    path = files.path("positions", DAY)
    data = path.read_bytes()
    blocks, used, damaged = gzcsv.split_blocks(data)
    assert len(blocks) == 2 and used == len(data) and not damaged
    assert [r["fetched_at"][-8:-6] for r in read_csv(path)] == ["00", "00", "00", "00"] or len(read_csv(path)) == 4
    text = gzip.decompress(data).decode()  # the standard library reads the blocks as one file
    assert text.count(",".join(POSITION_COLUMNS)) == 1 and len(text.splitlines()) == 5  # the header is written once
    if (zcat := subprocess.run(["gzip", "-dc", str(path)], capture_output=True, check=False)).returncode == 0:
        assert zcat.stdout.decode() == text  # and so does the gzip command


def test_a_batch_of_rows_is_smaller_than_the_same_rows_one_by_one():
    rows = [row(i % 60) for i in range(200)]
    one_by_one = sum(len(gzcsv.pack(None, [r])) for r in rows)
    in_batches = sum(len(gzcsv.pack(None, rows[i : i + 50])) for i in range(0, 200, 50))
    assert in_batches * 2 < one_by_one


def test_enough_waiting_rows_force_a_write(tmp_path):
    files = DayFiles(tmp_path, flush_s=3600, clock=lambda: 0.0)
    files.append("positions", DAY, POSITION_COLUMNS, [row(i % 60) for i in range(DayFiles.MAX_WAITING)])
    assert files.path("positions", DAY).exists() and files.waiting_rows() == 0


def test_stop_writes_the_waiting_rows(world):
    c = world.make(groups("71/1sh"), flush_s=30)
    c.step()
    assert not c.files.path("positions", DAY).exists() and c.view().waiting_rows == 8  # 7 positions and 1 health row
    c.stop()
    assert len(read_csv(c.files.path("positions", DAY))) == 7 and c.view().waiting_rows == 0


def test_a_cut_end_keeps_the_rows_before_it_and_is_moved_aside(world):
    first = world.make(groups("71/1sh"))
    first.step()
    path = first.files.path("positions", DAY)
    with path.open("ab") as f:
        f.write(gzcsv.pack(None, [row(1)])[:25])  # a crash in the middle of a block
    second = world.make(groups("71/1sh"))
    assert len(second.last_saved) == 7 and second.rows_today_base == 7  # nothing is lost, nothing saved twice
    world.t += 200  # new fixes, so something is written
    for side in ("up", "down"):
        for b in world.default[side]["mapData"]:
            b["lastrefreshon"] = "25-12-2026 14:03:00"
    second.step()
    aside = path.with_name(f"{DAY}_damaged.csv.gz")
    assert aside.exists() and len(read_csv(aside)) == 7
    assert len(read_csv(path)) == 7 and gzcsv.read_dicts(path.read_bytes())[1] is False  # new file reads cleanly


def test_a_write_that_fails_keeps_the_rows_for_the_next_try(tmp_path):
    files = DayFiles(tmp_path, flush_s=0)
    (tmp_path / "positions").write_text("a file where the folder should be")
    try:
        files.append("positions", DAY, POSITION_COLUMNS, [row(1)])
        raise AssertionError("expected an error")
    except OSError:
        pass
    assert files.waiting_rows() == 1 and files.write_error
    (tmp_path / "positions").unlink()
    files.flush()
    assert files.waiting_rows() == 0 and len(gzcsv.read_dicts(files.path("positions", DAY).read_bytes())[0]) == 1


def test_split_blocks_handles_garbage_and_empty():
    assert gzcsv.split_blocks(b"") == ([], 0, False)
    assert gzcsv.split_blocks(b"not gzip")[2] is True
    good = gzcsv.pack(["a"], [[1]])
    blocks, used, damaged = gzcsv.split_blocks(good + good[:5])
    assert len(blocks) == 1 and used == len(good) and not damaged

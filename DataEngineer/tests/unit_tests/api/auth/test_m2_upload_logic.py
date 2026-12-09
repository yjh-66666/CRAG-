"""M2 纯函数测试（不需要 MySQL）：上传校验与转换模块 ``dataengineer.tenant.upload``。

对应《Text2SQL 多租户改造任务书》第 7 节第 11 项（恶意文件被拒）里可以在接口之外验证的部分，
以及 6.4 的格式 / 数量 / 大小限制。运行不访问网络、不调用大模型。
"""

import csv
import hashlib
import io
import os
import sqlite3
import zipfile
from pathlib import Path

import pytest

from dataengineer.tenant import upload as up


def _csv_bytes(rows, header=("id", "region", "amount", "order_date")):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def _zip(path: Path, members: dict, compression=zipfile.ZIP_DEFLATED) -> Path:
    with zipfile.ZipFile(path, "w", compression) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def _sqlite(path: Path, statements=()) -> Path:
    with sqlite3.connect(str(path)) as c:
        c.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, region TEXT, amount REAL)")
        c.executemany("INSERT INTO orders(region, amount) VALUES (?, ?)", [("华南", 1.5), ("华北", 2.5)])
        for s in statements:
            c.execute(s)
    return path


ROWS = [(i, ["华南", "华北", "华东"][i % 3], round(i * 1.25, 2), f"2025-01-{i % 28 + 1:02d}") for i in range(1200)]


class TestFileName:
    @pytest.mark.parametrize("name", ["../../etc/passwd.sqlite", "dir/../../x.zip", "a\\b.sqlite", "C:\\x.sqlite", "x\x00.sqlite"])
    def test_path_characters_rejected(self, name):
        assert up.check_filename(name) is not None

    @pytest.mark.parametrize("name", ["data.exe", "data.txt", "data", "data.sqlite.zip.exe"])
    def test_wrong_extension_rejected(self, name):
        assert up.check_filename(name) is not None

    @pytest.mark.parametrize("name", ["订单.sqlite", "Calalog.DB", "tables.zip", "data.csv"])
    def test_allowed_names(self, name):
        assert up.check_filename(name) is None

    def test_missing_file(self):
        assert up.check_filename("") is not None
        assert up.check_filename(None) is not None

    def test_display_name_is_sanitised_and_bounded(self):
        assert up.display_name("../../../evil\x01.sqlite") == "evil.sqlite"
        assert up.display_name("") == "database"
        assert len(up.display_name("x" * 500 + ".sqlite")) == 100


class TestZipChecks:
    @staticmethod
    def _drain(reader):
        while reader.read(1024 * 1024):
            pass

    def test_traversal_entry_rejected(self, tmp_path):
        z = _zip(tmp_path / "bad.zip", {"../evil.csv": b"a\n1\n"})
        with pytest.raises(up.UploadRejected, match="不安全的路径"):
            up.check_zip(z)

    @pytest.mark.parametrize("name", ["/etc/evil.csv", "a/../../b.csv", "C:/x.csv", "a\\b.csv", "a//b.csv"])
    def test_other_unsafe_paths_rejected(self, tmp_path, name):
        z = _zip(tmp_path / "bad.zip", {name: b"a\n1\n"})
        with pytest.raises(up.UploadRejected, match="不安全的路径"):
            up.check_zip(z)

    def test_nested_normal_folders_are_accepted(self, tmp_path):
        z = _zip(tmp_path / "ok.zip", {"data/orders.csv": _csv_bytes(ROWS[:5])})
        assert up.check_zip(z) == 1

    def test_not_a_zip(self, tmp_path):
        p = tmp_path / "x.zip"
        p.write_bytes(b"PK\x03\x04 not really")
        with pytest.raises(up.UploadRejected, match="zip"):
            up.check_zip(p)

    def test_no_csv_rejected(self, tmp_path):
        z = _zip(tmp_path / "no.zip", {"readme.txt": b"x"})
        with pytest.raises(up.UploadRejected, match="没有 CSV"):
            up.check_zip(z)

    def test_too_many_tables_rejected(self, tmp_path):
        z = _zip(tmp_path / "many.zip", {f"t{i}.csv": b"a\n1\n" for i in range(31)})
        with pytest.raises(up.UploadRejected, match="30"):
            up.check_zip(z)

    def test_exactly_30_tables_accepted(self, tmp_path):
        z = _zip(tmp_path / "30.zip", {f"t{i}.csv": b"a\n1\n" for i in range(30)})
        assert up.check_zip(z) == 30

    def test_uncompressed_size_over_200mb_rejected(self, tmp_path):
        from unittest.mock import patch

        info = zipfile.ZipInfo("big.csv")
        info.file_size = up.MAX_UNCOMPRESSED_BYTES + 1
        z = _zip(tmp_path / "big.zip", {"big.csv": b"a\n1\n"})
        with patch.object(zipfile.ZipFile, "infolist", return_value=[info]):
            with pytest.raises(up.UploadRejected, match="200MB"):
                up.check_zip(z)

    def test_oversized_stream_stopped_while_decompressing(self):
        """真正的 zip 炸弹：压缩后很小、解压出来很大。解压流按实际字节数拦截，不看压缩包里的声明值。"""
        limit = up.MAX_UNCOMPRESSED_BYTES
        big = io.BytesIO(b"0" * (limit + 1024 * 1024))
        reader = up._CountingReader(big, limit)
        text = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
        with pytest.raises(up.UploadRejected, match="200MB"):
            while text.read(1024 * 1024):
                pass
        # 恰好到上限的文件可以完整读完，不会误报
        exact = up._CountingReader(io.BytesIO(b"0" * (limit // 4)), limit // 4)
        self._drain(exact)
        del big


class TestCsvToSqlite:
    def test_tables_types_and_row_count(self, tmp_path):
        z = _zip(
            tmp_path / "t.zip",
            {"orders.csv": _csv_bytes(ROWS), "customers.csv": _csv_bytes(ROWS[:7], ("c", "n"))},
        )
        out = tmp_path / "data.sqlite"
        assert up.csv_zip_to_sqlite(z, out) == 2
        tables = up.table_details(out)
        by = {t["name"]: t for t in tables}
        assert set(by) == {"orders", "customers"}
        assert by["orders"]["row_count"] == 1200 and by["customers"]["row_count"] == 7
        types = {c["name"]: c["type"] for c in by["orders"]["columns"]}
        assert types == {"id": "INTEGER", "region": "TEXT", "amount": "REAL", "order_date": "TEXT"}, types
        rows = up.sample_rows(out, "orders", 5)
        assert len(rows) == 5 and rows[0]["id"] == 0 and isinstance(rows[0]["amount"], float)

    def test_types_inferred_from_sample_stay_correct_after_500_rows(self, tmp_path):
        """前 500 行决定列类型；后面出现文字时 SQLite 仍按原样保存，不会丢数据。"""
        rows = [(i, "1", "x") for i in range(600)] + [(1000, "abc", "x")]
        z = _zip(tmp_path / "t.zip", {"t.csv": _csv_bytes(rows, ("id", "v", "s"))})
        out = tmp_path / "o.sqlite"
        up.csv_zip_to_sqlite(z, out)
        assert up.table_details(out)[0]["row_count"] == 601
        all_rows = up.sample_rows(out, "t", 20)
        assert len(all_rows) == 20

    def test_leading_zeros_and_names_are_sanitised(self, tmp_path):
        rows = [(1, "00123", 2.5)]
        z = _zip(tmp_path / "t.zip", {"2024 订单-明细.csv": _csv_bytes(rows, ("订单 编号", "code", "order-id", "订单 编号"))})
        out = tmp_path / "o.sqlite"
        up.csv_zip_to_sqlite(z, out)
        t = up.table_details(out)[0]
        assert t["name"] == "t_2024_订单_明细"  # 去掉特殊字符；数字开头加前缀；中文保留
        names = [c["name"] for c in t["columns"]]
        assert names == ["订单_编号", "code", "order_id", "订单_编号_2"]  # 空名 → c序号；重名列自动区分
        row = up.sample_rows(out, t["name"], 1)[0]
        assert row["code"] == "00123"  # TEXT，前导零保留

    def test_duplicate_table_names_and_ragged_rows(self, tmp_path):
        z = _zip(
            tmp_path / "t.zip",
            {"a/T.csv": b"x,y\n1,2\n", "b/t.csv": b"x,y\n1\n2,3,4\n"},  # 短行补空、长行截断
        )
        out = tmp_path / "o.sqlite"
        assert up.csv_zip_to_sqlite(z, out) == 2
        by = {t["name"]: t["row_count"] for t in up.table_details(out)}
        assert by == {"T": 1, "t_2": 2}, by  # 表名不区分大小写去重

    def test_gbk_encoded_csv(self, tmp_path):
        text = "地区,金额\n华南,1.5\n"
        z = _zip(tmp_path / "t.zip", {"g.csv": text.encode("gb18030")})
        out = tmp_path / "o.sqlite"
        up.csv_zip_to_sqlite(z, out)
        t = up.table_details(out)[0]
        assert [c["name"] for c in t["columns"]] == ["地区", "金额"]
        assert up.sample_rows(out, "g", 5)[0]["地区"] == "华南"

    def test_empty_csv_rejected(self, tmp_path):
        z = _zip(tmp_path / "t.zip", {"e.csv": b""})
        with pytest.raises(up.UploadRejected, match="空的"):
            up.csv_zip_to_sqlite(z, tmp_path / "o.sqlite")
        assert not (tmp_path / "o.sqlite").exists()


class TestSqliteInspection:
    def test_valid_database(self, tmp_path):
        p = _sqlite(tmp_path / "ok.sqlite")
        tables = up.inspect_sqlite(p)
        assert tables[0]["name"] == "orders"
        assert [c["name"] for c in tables[0]["columns"]] == ["id", "region", "amount"]

    def test_no_tables_rejected(self, tmp_path):
        p = tmp_path / "empty.sqlite"
        sqlite3.connect(str(p)).close()
        with pytest.raises(up.UploadRejected, match="没有表"):
            up.inspect_sqlite(p)

    def test_too_many_tables_rejected(self, tmp_path):
        p = _sqlite(tmp_path / "many.sqlite", [f"CREATE TABLE t{i} (a)" for i in range(30)])
        with pytest.raises(up.UploadRejected, match="30"):
            up.inspect_sqlite(p)

    def test_external_pointing_objects_rejected(self, tmp_path):
        p = _sqlite(tmp_path / "v.sqlite", ["CREATE VIEW v AS SELECT load_extension('x')"])
        with pytest.raises(up.UploadRejected, match="外部"):
            up.inspect_sqlite(p)
        p2 = _sqlite(tmp_path / "t.sqlite", ["CREATE TRIGGER trg BEFORE INSERT ON orders BEGIN SELECT load_extension('x'); END"])
        with pytest.raises(up.UploadRejected, match="外部"):
            up.inspect_sqlite(p2)
        # 规则本身：含 ATTACH / load_extension 的对象、非白名单虚拟表都算“可能指向外部”
        assert up._unsafe_in_sql("CREATE TRIGGER t AFTER INSERT ON a BEGIN ATTACH DATABASE 'x' AS y; END")
        assert up._unsafe_in_sql("CREATE VIRTUAL TABLE ext USING zipfile(data)")
        assert not up._unsafe_in_sql("CREATE TABLE orders(id INTEGER)")

    def test_fts5_virtual_table_is_allowed(self, tmp_path):
        p = _sqlite(tmp_path / "f.sqlite", ["CREATE VIRTUAL TABLE fts USING fts5(content)"])
        assert {"orders", "fts"} <= {t["name"] for t in up.inspect_sqlite(p)}

    def test_corrupt_file_rejected(self, tmp_path):
        p = tmp_path / "corrupt.sqlite"
        p.write_bytes(os.urandom(4096))
        with pytest.raises(up.UploadRejected):
            up.inspect_sqlite(p)

    def test_wal_mode_upload_is_converted_to_rollback_journal(self, tmp_path):
        src = _sqlite(tmp_path / "wal.sqlite")
        with sqlite3.connect(str(src)) as c:
            assert c.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        out = tmp_path / "out" / "data.sqlite"
        out.parent.mkdir()
        up.sqlite_upload_to_database(src, out)
        assert up.table_details(out)[0]["row_count"] == 2
        assert oct(out.stat().st_mode & 0o777) == "0o444"

    def test_inspection_never_modifies_the_file(self, tmp_path):
        p = _sqlite(tmp_path / "ok.sqlite")
        before = hashlib.sha256(p.read_bytes()).hexdigest()
        up.inspect_sqlite(p)
        up.table_details(p)
        up.sample_rows(p, "orders")
        assert hashlib.sha256(p.read_bytes()).hexdigest() == before


class TestSamplesAndLimits:
    @staticmethod
    def _drain(reader):
        while reader.read(1024 * 1024):
            pass

    def test_sample_is_capped_at_20_and_table_must_exist(self, tmp_path):
        p = _sqlite(tmp_path / "ok.sqlite")
        with sqlite3.connect(str(p)) as c:
            c.executemany("INSERT INTO orders(region, amount) VALUES (?, ?)", [("r", i) for i in range(40)])
        assert len(up.sample_rows(p, "orders", 1000)) == 20
        assert len(up.sample_rows(p, "orders")) == 20
        with pytest.raises(KeyError):
            up.sample_rows(p, "orders; DROP TABLE orders", 5)
        with pytest.raises(KeyError):
            up.sample_rows(p, "sqlite_master", 5)

    def test_copy_with_limit(self, tmp_path):
        out = tmp_path / "copy.bin"
        assert up.copy_with_limit(io.BytesIO(b"x" * 10), out, 10, "too big") == 10
        with pytest.raises(up.UploadRejected, match="too big"):
            up.copy_with_limit(io.BytesIO(b"x" * 11), out, 10, "too big")
        assert not out.exists()

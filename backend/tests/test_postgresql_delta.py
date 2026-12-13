"""Regression for updates below the high-water mark and a deleted sequence tail."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3

import pytest
import sqlalchemy as sa


def test_delta_preserves_row_images_and_sequence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from omi_postgres_delta import capture_delta

    original = tmp_path / "original.db"
    final = tmp_path / "final.db"
    with closing(sqlite3.connect(original)) as db:
        db.executescript("""
            CREATE TABLE sample(id INTEGER PRIMARY KEY AUTOINCREMENT, value);
            CREATE TABLE composite(symbol TEXT, slot TEXT, value, PRIMARY KEY(symbol,slot));
            INSERT INTO sample VALUES (-4,1), (1,NULL), (200005,'old'), (200006,'deleted');
            INSERT INTO composite VALUES ('tw','a','same'),('us','b','before');
        """)
    shutil.copyfile(original, final)
    with closing(sqlite3.connect(final)) as db:
        db.executescript("""
            UPDATE sample SET value=1.0 WHERE id=-4;
            INSERT INTO sample VALUES (3,X'00FF');
            DELETE FROM sample WHERE id=200006;
            UPDATE composite SET symbol='US',value=NULL WHERE symbol='us';
        """)
    md = sa.MetaData()
    sa.Table("sample", md, sa.Column("id", sa.Integer, primary_key=True), sa.Column("value", sa.String))
    sa.Table("composite", md, sa.Column("symbol", sa.String, primary_key=True),
             sa.Column("slot", sa.String, primary_key=True), sa.Column("value", sa.String))
    path = capture_delta(tmp_path, md.tables, original, final, ("old","new"))
    assert capture_delta(tmp_path, md.tables, original, final, ("old","new")) == path
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as delta:
        assert delta.execute("SELECT * FROM _origin").fetchall() == [("old","new")]
        assert delta.execute("SELECT relation,inserts,updates,deletes,next_identity FROM _receipt ORDER BY relation").fetchall() == [
            ("composite",1,0,1,None), ("sample",1,1,1,200007)]
        assert delta.execute("SELECT _change,id,value,typeof(value) FROM sample ORDER BY id").fetchall() == [
            ("update",-4,1.0,"real"), ("insert",3,b"\x00\xff","blob"), ("delete",200006,"deleted","text")]
        assert delta.execute("SELECT * FROM composite ORDER BY symbol").fetchall() == [
            ("insert","US","b",None), ("delete","us","b","before")]
    with closing(sqlite3.connect(path)) as edited:
        edited.execute("UPDATE sample SET value=1 WHERE id=-4")
        edited.commit()
    with pytest.raises(ValueError, match="Delta receipt mismatch: sample"):
        capture_delta(tmp_path, md.tables, original, final, ("old","new"))

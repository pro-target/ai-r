import json

from ai_r.parsers._common import iter_jsonl_records


def test_many_short_records_do_not_copy_the_remaining_chunk_per_line(monkeypatch, tmp_path):
    copied = 0

    class Chunk(str):
        def __getitem__(self, key):
            nonlocal copied
            part = super().__getitem__(key)
            copied += len(part)
            return Chunk(part)

        def __add__(self, suffix):
            return Chunk(str(self) + str(suffix))

        def __radd__(self, prefix):
            return Chunk(prefix + str(self))

    rows = [{"num": i, "text": "界"} for i in range(1024)]
    data = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    chunks = iter([Chunk(data[:7]), Chunk(data[7:]), ""])

    class Reader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return next(chunks)

    path = tmp_path / "records.jsonl"
    monkeypatch.setattr(type(path), "open", lambda *args, **kwargs: Reader())
    assert list(iter_jsonl_records(path)) == rows
    assert copied <= 3 * len(data)

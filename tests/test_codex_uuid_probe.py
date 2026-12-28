"""The UUID probe reads a bounded header and keeps scanning the same stream."""
import pytest

from ai_r.events import query
from ai_r.parsers import codex


@pytest.mark.parametrize("length", [30_000, 53_446, 1_200_000])
def test_header_reader_limits_text_decoding_before_probing_rest(fake_codex_session, monkeypatch, length):
    path = fake_codex_session
    needle = "11111111-1111-4111-8111-111111111111"
    data = path.read_bytes().replace(b"/tmp/work", b"x" * length).replace(
        b"Done.", b"x" * 1_100_000 + needle.encode()
    )
    path.write_bytes(data)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert expected
    header = codex._header_uuid
    totals = []

    def trace(path, stamp, source):
        total = 0

        def read(size):
            nonlocal total
            chunk = source(size)
            total += len(chunk)
            return chunk

        uid = header(path, stamp, read)
        totals.append(total)
        return uid

    monkeypatch.setattr(codex, "_header_uuid", trace)
    assert query(agent="codex", text=needle) == expected
    assert len(totals) == 1
    assert totals[0] >= length
    if length < 64 * 1024:
        assert totals[0] <= 72 * 1024

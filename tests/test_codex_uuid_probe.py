"""The UUID probe reads a bounded header and keeps scanning the same stream."""
import pytest

from ai_r.events import query
from ai_r.parsers import codex
from ai_r.parsers import _uuid_probe


@pytest.mark.parametrize("token", [b"2E85104E-D387-44B8-AD06-5A431BAA79C1", b"\\u0041"])
def test_probe_checks_boundaries_without_copying_whole_blocks(monkeypatch, token):
    needle = b"2e85104e-d387-44b8-ad06-5a431baa79c1"
    sizes = []
    check = _uuid_probe.possible

    def measure(data, key):
        sizes.append(len(data))
        return check(data, key)

    monkeypatch.setattr(_uuid_probe, "possible", measure)
    for split in range(1, len(token)):
        chunks = iter([b"x" * 4096 + token[:split], token[split:] + b"y" * 4096])
        assert _uuid_probe.Probe(lambda size: next(chunks, b""), needle).finish()
    assert max(sizes) <= 4096 + len(token)
    single_bytes = iter(bytes([byte]) for byte in token)
    assert _uuid_probe.Probe(lambda size: next(single_bytes, b""), needle).finish()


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

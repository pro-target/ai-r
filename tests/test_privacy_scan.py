import json
import os

import pytest

from ai_r.cli import main


def invoke(path, capsys, *extra):
    rc = main(["scan", str(path), "--json", *map(str, extra)])
    out, err = capsys.readouterr()
    assert not err
    assert str(path) not in out
    return rc, json.loads(out)


def test_findings_and_exclusions(tmp_path, capsys):
    terms = tmp_path / "terms"
    terms.write_text("HiddenMarker\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "index").write_text("hiddenmarker")
    (tmp_path / "file").write_text(
        "User: hiddenmarker\n/home/test/d /Users/test/d C:\\Users\\test\\x\n" +
        "ghp_" + "1" * 36)
    rc, result = invoke(tmp_path, capsys, "--terms-file", terms)
    assert rc == 1
    assert result == {"files_scanned": 1, "incomplete": {}, "findings": {
        "HOME_PATH": 3, "TRANSCRIPT_ROLE": 1, "PRIVATE_TERM": 1, "GITHUB_TOKEN": 1}}


def test_clean_and_missing(tmp_path, capsys):
    p = tmp_path / "public"
    p.write_text("example.org and user interface")
    assert invoke(p, capsys) == (0, {"files_scanned": 1, "findings": {}, "incomplete": {}})
    assert invoke(p / "missing", capsys)[0] == 2


@pytest.mark.parametrize("kind", ["link", "fifo", "large", "binary"])
def test_incomplete_with_findings(tmp_path, capsys, kind):
    (tmp_path / "regular").write_text("assistant: demo")
    special = tmp_path / "special"
    if kind == "link":
        special.symlink_to(tmp_path.parent)
    elif kind == "fifo":
        os.mkfifo(special)
    elif kind == "large":
        special.write_bytes(b" " * (2**20 + 1))
    else:
        special.write_bytes(b"\0demo")
    rc, result = invoke(tmp_path, capsys)
    assert rc == 2 and result["files_scanned"] == 1
    assert result["findings"] == {"TRANSCRIPT_ROLE": 1}
    assert sum(result["incomplete"].values()) == 1


def test_private_dictionary_is_excluded_by_identity(tmp_path, capsys):
    terms = tmp_path / "private-words"
    terms.write_text("green\nGREEN\n")
    os.link(terms, tmp_path / "dictionary-alias")
    (tmp_path / "document").write_text("Green and green and yellow")
    assert invoke(tmp_path, capsys, "--terms-file", terms) == (
        1, {"files_scanned": 1, "findings": {"PRIVATE_TERM": 2}, "incomplete": {}}
    )


def test_link_in_parent_and_invalid_terms(tmp_path, capsys):
    data = tmp_path / "data"
    data.mkdir()
    doc = data / "document"
    doc.write_text("system: private material")
    link = tmp_path / "alias"
    link.symlink_to(data)
    assert invoke(link / doc.name, capsys)[0] == 2
    dictionary = tmp_path / "dictionary"
    dictionary.symlink_to(doc)
    assert invoke(data, capsys, "--terms-file", dictionary) == (
        2, {"files_scanned": 0, "findings": {}, "incomplete": {"terms_file": 1}}
    )


def test_invalid_scan_argument_is_not_echoed(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["scan", "document", "--private-argument"])
    assert exc.value.code == 2
    assert "private-argument" not in capsys.readouterr().err


def test_empty_and_dictionary_only_are_incomplete(tmp_path, capsys):
    assert invoke(tmp_path, capsys)[0] == 2
    dictionary = tmp_path / "dictionary"
    dictionary.write_text("sample")
    for source in (tmp_path, dictionary):
        assert invoke(source, capsys, "--terms-file", dictionary)[0] == 2


def test_unavailable_secure_open(tmp_path, capsys, monkeypatch):
    monkeypatch.delattr(os, "O_NOFOLLOW")
    assert invoke(tmp_path, capsys)[0] == 2


def test_file_urls_serialized_paths_and_cr(tmp_path, capsys):
    doc = tmp_path / "data"
    doc.write_bytes((
        'file:///home/demo/n file:///Users/demo/n ' +
        json.dumps({"path": r"C:\Users\demo\n"}) +
        '\rUser: one\rAssistant: two\rhttps://example.org/home/demo/path'
    ).encode())
    rc, result = invoke(doc, capsys)
    assert rc == 1
    assert result["findings"] == {"HOME_PATH": 3, "TRANSCRIPT_ROLE": 2}


@pytest.mark.parametrize("flag", ["--json", "--help"])
def test_invalid_scan_option_value_is_private(capsys, flag):
    with pytest.raises(SystemExit) as exc:
        main(["scan", "document", flag + "=/tmp/private-example"])
    assert exc.value.code == 2
    assert "private-example" not in capsys.readouterr().err


def test_blank_terms_file_is_incomplete(tmp_path, capsys):
    doc = tmp_path / "doc"
    doc.write_text("clean")
    dictionary = tmp_path / "terms"
    dictionary.write_text(" \n")
    rc, result = invoke(doc, capsys, "--terms-file", dictionary)
    assert rc == 2 and result["incomplete"] == {"terms_file": 1}

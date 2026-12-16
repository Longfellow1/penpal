"""Deliverable extraction (caller requirement R07)."""
from penpal.search.deliverables import extract_deliverables


def test_links_and_paths_in_order():
    text = "最新 PRD 在飞书：https://example.feishu.cn/docx/FAKEPRD0001 ，本地副本 docs/prd/penpal-v2.md。"
    assert extract_deliverables(text) == [
        {"kind": "url", "value": "https://example.feishu.cn/docx/FAKEPRD0001"},
        {"kind": "path", "value": "docs/prd/penpal-v2.md"},
    ]


def test_versions_and_bare_names_are_not_paths():
    assert extract_deliverables("released v0.5.0 (1.2.3), see foo.bar and a/b") == []


def test_url_path_is_not_a_file_path_and_trailing_punctuation_is_dropped():
    out = extract_deliverables("open https://github.com/a/b/blob/main/README.md. then ~/notes/x.txt, /Users/a/r.pdf")
    assert [d["value"] for d in out] == ["https://github.com/a/b/blob/main/README.md", "~/notes/x.txt", "/Users/a/r.pdf"]


def test_dedup_and_limit():
    text = " ".join(f"https://e.com/{i} https://e.com/{i}" for i in range(9))
    assert len(extract_deliverables(text)) == 5
    assert extract_deliverables(None) == [] and extract_deliverables("") == []

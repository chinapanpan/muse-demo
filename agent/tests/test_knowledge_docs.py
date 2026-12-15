from muse.google_docs import read_mock, session_uri_from
from muse.knowledge import LocalMarkdownKnowledge, format_snippets


def test_local_knowledge_finds_rules():
    kb = LocalMarkdownKnowledge()
    hits = kb.search("酒店取消政策")
    assert hits and "取消" in hits[0].text
    out = format_snippets(kb.name, hits)
    assert out.startswith('<knowledge source="platform"')


def test_mock_doc_wrapped_untrusted():
    out = read_mock("《半马训练计划》")
    assert 'trust="untrusted"' in out and "第 1–4 周" in out
    assert "可用文档" in read_mock("不存在的文档")


def test_session_uri_from():
    assert session_uri_from("urn:ietf:params:oauth:request_uri:abc") == "urn:ietf:params:oauth:request_uri:abc"
    url = "https://bedrock-agentcore.ap-northeast-1.amazonaws.com/identities/oauth2/authorize?request_uri=urn%3Aietf%3Aparams%3Aoauth%3Arequest_uri%3Aabc"
    assert session_uri_from(url) == "urn:ietf:params:oauth:request_uri:abc"
    assert session_uri_from("https://x.example.com/cb?foo=1") == ""

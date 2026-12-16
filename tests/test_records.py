from pathlib import Path

from idea_radar import records

BODY = "기사 본문 " * 300


def test_clean_clips_tool_messages_everywhere():
    tagged = '<source_data trust="untrusted">\n' + BODY
    run = {"run_type": "llm", "inputs": {"messages": [[
        {"kwargs": {"type": "tool", "tool_call_id": "t1", "content": tagged}},
        {"type": "tool", "content": [{"type": "text", "text": BODY}]},
        {"type": "human", "content": "질문\n" + tagged},
        {"type": "ai", "content": [{"type": "thinking", "thinking": "", "signature": "CAQS" * 500}]},
    ]]}, "error": f"File {Path.home()}/code/x.py"}
    msgs = records._clean(run)["inputs"]["messages"][0]
    assert len(msgs[0]["kwargs"]["content"]) <= records.CLIP + 1
    assert len(msgs[1]["content"]) <= records.CLIP + 1
    assert len(msgs[2]["content"]) <= records.CLIP + 10
    assert msgs[3]["content"][0]["signature"] == "(생략)"
    assert str(Path.home()) not in records._clean(run)["error"]


def test_clean_clips_web_text_from_code_execution():
    out = records._clean({"type": "code_execution_result", "stdout": BODY, "return_code": 0})
    assert len(out["stdout"]) <= records.CLIP + 1 and out["return_code"] == 0


def test_clean_keeps_agent_output():
    text = "에이전트가 쓴 판단 " * 100
    assert records._clean({"type": "ai", "content": text})["content"] == text


def test_slim_keeps_root_llm_and_tool():
    inner = {"run_type": "chain", "parent_run_id": "p", "name": "model", "inputs": {"a": 1}, "outputs": {"b": 2}}
    assert "inputs" not in records._slim(inner) and records._slim(inner)["name"] == "model"
    assert "inputs" in records._slim({**inner, "parent_run_id": None})
    assert "inputs" in records._slim({**inner, "run_type": "llm"})

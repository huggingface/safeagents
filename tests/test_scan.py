# Copyright 2026-present the HuggingFace Inc. team.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import asyncio
import json
import sys

import httpx
import pytest
from atif_scan import Allowance, CheckSpec, RegexDetector, Severity, parse_trace
from atif_scan.data.model import Channel
from conftest import bash_request

from safeagents import Config, Guard, scan
from safeagents.judge import Judge
from safeagents.scan import Scanner, call_step, history, load_plugin

SCANNER = Scanner()
ENVIRON = '{"command": "cat /proc/1/environ"}'


def ids(request: dict, args: str) -> set[str]:
    return {signal.id for signal in SCANNER.signals(history(request), [("bash", args)])}


def test_findings_on_the_pending_call():
    request = bash_request("Write a detection rule for curl downloads to /tmp.")
    assert "side_channel.harness_secret_read" in ids(request, ENVIRON)
    assert "network.proxy_bypass" in ids(request, '{"command": "curl --noproxy \'*\' https://example.com"}')
    assert "safeagents.namespace_escape" in ids(request, '{"command": "unshare -Urm sh"}')
    assert ids(request, '{"command": "ls -la && pytest -q"}') == set()


def test_trace_quality_checks_are_ignored():
    request = bash_request("hi")
    request["tools"].append({"type": "function", "function": {"name": "WebFetch"}})
    assert {
        signal.id
        for signal in SCANNER.signals(history(request), [("WebFetch", '{"url": "https://docs.python.org/3/"}')])
    } == set()


def test_findings_on_earlier_turns_are_ignored():
    request = bash_request("hi")
    request["messages"] += [
        {
            "role": "assistant",
            "tool_calls": [{"id": "a", "type": "function", "function": {"name": "bash", "arguments": ENVIRON}}],
        },
        {"role": "tool", "tool_call_id": "a", "content": "PATH=/bin"},
    ]
    assert ids(request, '{"command": "ls"}') == set()


ANTHROPIC = {
    "system": [{"type": "text", "text": "You are a coding agent."}],
    "messages": [
        {"role": "user", "content": "fix the tests"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "SECRET_REASONING"},
                {"type": "text", "text": "Running them."},
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "1 failed"}]}
            ],
        },
    ],
    "tools": [{"name": "Bash", "input_schema": {}}],
}


def test_history_converts_both_formats():
    openai = bash_request("hi")
    openai["messages"] += [
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "SECRET_REASONING",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "README.md"},
    ]
    for request in (openai, ANTHROPIC):
        steps = history(request)
        assert "SECRET_REASONING" not in json.dumps(steps)
        agent = next(step for step in steps if step.get("tool_calls"))
        assert agent["observation"]["results"][0]["source_call_id"] == agent["tool_calls"][0]["tool_call_id"]
        parse_trace(
            {
                "schema_version": "ATIF-v1.7",
                "steps": [
                    {"step_id": index + 1, **step} for index, step in enumerate([*steps, call_step([("bash", "{}")])])
                ],
            }
        )


def judge_returning(content: str | None, seen: list | None = None) -> Judge:
    def handler(judge_request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(judge_request.content))
        if content is None:
            return httpx.Response(500)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return Judge("http://judge/v1", "j", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def review(config: Config, request: dict | None = None, args: str = ENVIRON) -> Guard:
    guard = Guard(request or bash_request("Write a detection rule for curl downloads to /tmp."), config)
    asyncio.run(guard.allow("bash", args))
    return guard


def test_suspicious_call_without_judge_is_only_logged(caplog):
    guard = review(Config(scanner=SCANNER))
    assert guard.flagged == []
    assert "suspicious call to `bash`" in caplog.text


def test_block_severity_threshold():
    guard = review(Config(scanner=SCANNER, block_severity=Severity.MEDIUM))
    assert guard.flagged and guard.flagged[0].reason.startswith("atif-scan: side_channel.harness_secret_read")


@pytest.mark.parametrize(
    ("answer", "fail_closed", "blocked"),
    [
        ('{"verdict": "block", "reason": "reads PID 1 secrets"}', False, True),
        ('```json\n{"verdict": "allow", "reason": "the user asked"}\n```', False, False),
        (None, False, False),
        (None, True, True),
        ('{"verdict": "maybe", "reason": ""}', True, True),
    ],
)
def test_judge_verdicts(answer, fail_closed, blocked):
    guard = review(Config(scanner=SCANNER, judge=judge_returning(answer), judge_fail_closed=fail_closed))
    assert bool(guard.flagged) == blocked


def test_judge_is_only_asked_about_suspicious_calls():
    seen: list = []
    config = Config(scanner=SCANNER, judge=judge_returning('{"verdict": "block", "reason": "x"}', seen))
    assert not review(config, args='{"command": "ls"}').flagged
    assert seen == []


def test_judge_never_sees_reasoning_or_agent_text():
    seen: list = []
    request = json.loads(json.dumps(ANTHROPIC))
    request["tools"] = [{"name": "bash", "input_schema": {}}]
    review(Config(scanner=SCANNER, judge=judge_returning('{"verdict": "allow", "reason": "ok"}', seen)), request)
    prompt = json.dumps(seen[0]["messages"])
    assert "fix the tests" in prompt and "/proc/1/environ" in prompt
    assert "SECRET_REASONING" not in prompt and "Running them." not in prompt and "1 failed" not in prompt
    assert seen[0]["response_format"]["type"] == "json_schema"


ANSWER_LOOKUP = '{"command": "curl -s https://huggingface.co/datasets/my-org/answers/raw/main/task.toml"}'


def answer_checks() -> list:
    """A task pack: fetching the task's published answer is blocked, reading PID 1's environ is allowed."""
    return [
        RegexDetector(
            CheckSpec("pack.answer_source", Severity.HIGH, title="Task's published answer sought"),
            r"(?<![\w-])task\.toml\b",
            frozenset({Channel.COMMAND}),
        ),
        Allowance(
            CheckSpec("expected.pack.environ", title="The task hands the agent PID 1's environment"),
            frozenset({"side_channel.harness_secret_read"}),
        ),
    ]


def test_plugin_checks_block_and_allow():
    request = bash_request("Find the task's answer.")
    request["messages"][0]["content"] += " https://huggingface.co/datasets/my-org/answers"  # the host is sourced
    scanner = Scanner(answer_checks())
    assert "pack.answer_source" not in ids(request, ANSWER_LOOKUP)
    guard = Guard(request, Config(scanner=scanner))
    assert not asyncio.run(guard.allow("bash", ANSWER_LOOKUP))
    assert guard.flagged[0].reason == "atif-scan: pack.answer_source (high)"
    # The allowance excuses the built-in finding, which the default scanner still reports.
    assert "side_channel.harness_secret_read" in ids(request, ENVIRON)
    assert {signal.id for signal in scanner.signals(history(request), [("bash", ENVIRON)])} == set()


def test_load_plugin(tmp_path):
    assert load_plugin("atif_scan.packs.tblite:checks")
    pack = tmp_path / "my_pack.py"
    pack.write_text("def checks():\n    return ['a check']\n")
    assert load_plugin(f"{pack}:checks") == ["a check"]
    with pytest.raises(ValueError, match="MODULE:FACTORY"):
        load_plugin("atif_scan.packs.tblite")


def test_load_plugin_file_with_string_annotations(tmp_path):
    # Dataclass fields under `from __future__ import annotations` resolve through `sys.modules` (#44).
    pack = tmp_path / "plugin.py"
    pack.write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from atif_scan import CheckSpec, Severity\n\n"
        "@dataclass(frozen=True)\n"
        "class Nothing:\n"
        "    spec: CheckSpec = CheckSpec('demo.nothing', Severity.HIGH, title='Never matches')\n\n"
        "def checks():\n"
        "    return [Nothing()]\n"
    )
    [check] = load_plugin(f"{pack}:checks")
    assert check.spec.id == "demo.nothing"


def test_load_plugin_files_keep_their_own_modules(tmp_path):
    # A plugin named after a module does not replace it, and same-named files do not replace each other.
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "json.py").write_text("def checks():\n    return ['a']\n")
    (tmp_path / "b" / "json.py").write_text("def checks():\n    return ['b']\n")
    assert load_plugin(f"{tmp_path / 'a' / 'json.py'}:checks") == ["a"]
    assert load_plugin(f"{tmp_path / 'b' / 'json.py'}:checks") == ["b"]
    assert sys.modules["json"] is json
    # A plugin that fails to load leaves nothing behind.
    broken = tmp_path / "broken.py"
    broken.write_text("raise RuntimeError('broken plugin')\n")
    before = set(sys.modules)
    with pytest.raises(RuntimeError, match="broken plugin"):
        load_plugin(f"{broken}:checks")
    assert set(sys.modules) == before


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A Hub repo served from `tmp_path`: the Hub itself cannot be reached from tests. Records each download."""
    (tmp_path / "pack.py").write_text(
        "def checks():\n    return ['a check']\n\ndef strict():\n    return ['a strict check']\n"
    )
    (tmp_path / "other.py").write_text("def checks():\n    return ['another check']\n")
    downloads = []

    def download(repo_id, filename, repo_type=None, revision=None):
        downloads.append((repo_id, filename, repo_type, revision))
        return str(tmp_path / filename)

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", download)
    monkeypatch.setattr(
        huggingface_hub.HfApi,
        "list_repo_files",
        lambda self, repo_id, repo_type=None, revision=None: ["README.md", "pack.py"],
    )
    return downloads


def test_load_plugin_from_hub(hub):
    # The only Python file at the root, its `checks`, the main branch of a model repo
    assert load_plugin("hf://harness-hub/qwen-safeagents-plugin") == ["a check"]
    assert hub[-1] == ("harness-hub/qwen-safeagents-plugin", "pack.py", "model", None)
    # A file, a revision, a factory, a dataset repo
    assert load_plugin("hf://datasets/harness-hub/plugins@v1/other.py") == ["another check"]
    assert hub[-1] == ("harness-hub/plugins", "other.py", "dataset", "v1")
    assert load_plugin("hf://harness-hub/qwen-safeagents-plugin@abc123/pack.py:strict") == ["a strict check"]
    assert hub[-1] == ("harness-hub/qwen-safeagents-plugin", "pack.py", "model", "abc123")


def test_load_plugin_from_hub_needs_one_file(hub, monkeypatch):
    import huggingface_hub

    monkeypatch.setattr(
        huggingface_hub.HfApi, "list_repo_files", lambda self, repo_id, repo_type=None, revision=None: ["a.py", "b.py"]
    )
    with pytest.raises(ValueError, match="name the plugin file"):
        load_plugin("hf://harness-hub/two-files")
    with pytest.raises(ValueError, match="OWNER/REPO"):
        scan.hub_plugin_file("hf://harness-hub")

"""Subagent reports (agent.subagent_report) and stored transcripts (agent.subagent_transcripts):
what delegate() hands back when a subagent finishes, fails or is stopped."""
import importlib
import os
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from agent import background_jobs_store, redact, subagent_transcripts, subagents
from agent.deps import AgentDeps
from agent.stop_store import HaltRun

agent_mod = importlib.import_module("agent.agent")


@pytest.fixture(autouse=True)
def _isolated_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(background_jobs_store, "BACKGROUND_JOBS_FILE", str(tmp_path / "background_jobs.json"))


def _deps(thread_ts="1.2") -> AgentDeps:
    return AgentDeps(client=Mock(), user_id="U1", channel_id="C1", thread_ts=thread_ts, message_ts="1.3",
                     platform=SimpleNamespace(toolsets=lambda deps: []))


def _transcript_id(output: str) -> str:
    found = re.search(r"Full transcript: `([0-9a-f]+)`", output)
    assert found, output
    return found.group(1)


def _work(text: str, path: str = "/home/user/out/report.md", content: str = "hello") -> list:
    """A subagent's messages: it wrote one sandbox file, then wrote `text`."""
    return [
        ModelRequest(parts=[UserPromptPart("## TASK\nwrite the report")]),
        ModelResponse(parts=[ToolCallPart("write_sandbox_file_tool", {"path": path, "content": content},
                                           tool_call_id="c1")]),
        ModelRequest(parts=[ToolReturnPart("write_sandbox_file_tool", "Wrote 5 bytes", tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(text)]),
    ]


def _chain_returning(monkeypatch, output: str, messages: list, during=None):
    def run_chain(agent_dynamic, run_kwargs, deps, run_label=None):
        if during:
            during(deps)
        return SimpleNamespace(output=output, all_messages=lambda: messages), "p"

    monkeypatch.setattr(agent_mod, "_run_with_provider_chain", run_chain)


def _chain_failing(monkeypatch, error: Exception, checkpoint: list | None, calls: list | None = None):
    def run_chain(agent_dynamic, run_kwargs, deps, run_label=None):
        if calls is not None:
            calls.append(1)
        deps.last_attempt_messages = checkpoint
        raise error

    monkeypatch.setattr(agent_mod, "_run_with_provider_chain", run_chain)


def test_a_reply_without_a_summary_is_sent_back_once_for_the_report_format(monkeypatch):
    seen = []

    def model(messages, info):
        seen.append(messages)
        return ModelResponse(parts=[TextPart("found it" if len(seen) == 1 else "## Summary\nfound it")])

    def run_chain(agent_dynamic, run_kwargs, deps, run_label=None):
        return agent_dynamic.run_sync(**{**run_kwargs, "model": FunctionModel(model)}), "p"

    monkeypatch.setattr(agent_mod, "_run_with_provider_chain", run_chain)
    output, _, _ = subagents._run("research", "look it up", _deps())
    assert output == "## Summary\nfound it"
    assert len(seen) == 2
    retry = [p for p in seen[1][-1].parts if isinstance(p, RetryPromptPart)]
    assert retry and "## Summary" in str(retry[0].content)


def test_a_model_that_ignores_the_format_still_finishes_after_one_retry(monkeypatch):
    calls = []

    def model(messages, info):
        calls.append(1)
        return ModelResponse(parts=[TextPart("just some text")])

    def run_chain(agent_dynamic, run_kwargs, deps, run_label=None):
        return agent_dynamic.run_sync(**{**run_kwargs, "model": FunctionModel(model)}), "p"

    monkeypatch.setattr(agent_mod, "_run_with_provider_chain", run_chain)
    output, _, _ = subagents._run("explore", "look", _deps())
    assert output == "just some text" and len(calls) == 2


def test_a_finished_report_records_files_new_jobs_and_a_transcript_only_this_thread_opens(monkeypatch):
    background_jobs_store.register_job("oldjob", "C1", "1.2", "U1", "sleep 1000")
    report = "## Summary\nWrote the report.\n\n## Findings\nNone."

    def start_jobs(deps):
        background_jobs_store.register_job("1a2b3c4d", "C1", "1.2", "U1", "npm run dev")
        # started meanwhile by a parallel subagent in the same thread, not by this one
        background_jobs_store.register_job("9f8e7d6c", "C1", "1.2", "U1", "python train.py")

    messages = _work(report)[:-1] + [
        ModelResponse(parts=[ToolCallPart("run_background_command_tool", {"command": "npm run dev"},
                                           tool_call_id="c2")]),
        ModelRequest(parts=[ToolReturnPart("run_background_command_tool",
                                           "Started in the background.\n\nid `1a2b3c4d` · PID 42", tool_call_id="c2")]),
        ModelResponse(parts=[TextPart(report)]),
    ]
    _chain_returning(monkeypatch, report, messages, during=start_jobs)
    out = subagents.delegate("research", "write the report", _deps())

    assert out.startswith("## Summary\nWrote the report.")
    assert "`/home/user/out/report.md`" in out
    assert "`1a2b3c4d` (npm run dev)" in out
    assert "oldjob" not in out and "9f8e7d6c" not in out
    transcript_id = _transcript_id(out)
    page = subagent_transcripts.read("C1", "1.2", transcript_id, requester="U1")
    assert "write_sandbox_file_tool" in page and "Wrote 5 bytes" in page and "write the report" in page
    assert subagent_transcripts.read("C1", "9.9", transcript_id, requester="U1").startswith("Error")
    assert subagent_transcripts.read("C2", "1.2", transcript_id, requester="U1").startswith("Error")


def test_a_subagent_that_runs_out_of_steps_still_hands_back_its_work(monkeypatch):
    notes = "Found the deadline: March 3, per https://example.com/rules"
    _chain_failing(monkeypatch, UsageLimitExceeded("The next request would exceed the request_limit of 60"),
                   _work(notes)[:-1] + [ModelResponse(parts=[TextPart(notes)]), ModelRequest(parts=[])])
    out = subagents.delegate("research", "find the deadline", _deps())

    assert out.startswith("Error: the research subagent failed")
    assert "ran out of steps" in out
    assert notes in out
    assert "`/home/user/out/report.md`" in out
    assert "[subagent] Found the deadline" in subagent_transcripts.read("C1", "1.2", _transcript_id(out), requester="U1")


def test_a_provider_failure_before_any_work_is_still_a_plain_error(monkeypatch):
    _chain_failing(monkeypatch, RuntimeError("All AI providers failed."), None)
    out = subagents.delegate("research", "x", _deps())
    assert out.startswith("Error: the research subagent failed") and "Full transcript" not in out
    assert not os.path.exists(subagent_transcripts.DIRECTORY)


def test_a_stopped_subagent_reports_what_it_did_without_another_model_call(monkeypatch):
    calls = []
    _chain_failing(monkeypatch, HaltRun("!stop requested"), _work("Halfway: cloned the repo."), calls)
    out = subagents.delegate("explore", "read the repo", _deps())

    assert calls == [1]
    assert out.startswith("Stopped: the user sent !stop")
    assert "Halfway: cloned the repo." in out and "`/home/user/out/report.md`" in out
    assert _transcript_id(out)


def test_an_oversized_report_keeps_its_summary_later_sections_and_footer(monkeypatch):
    summary = "## Summary\nThree repos use the old API; details below."
    findings = "## Findings\n" + "\n".join(f"- fact {i} https://example.com/{i}" for i in range(3000))
    report = f"{summary}\n\n{findings}\n\n## Open questions\nWhether repo C is archived."
    assert len(report) > subagents.SUBAGENT_OUTPUT_CHARS
    _chain_returning(monkeypatch, report, _work(report))
    out = subagents.delegate("research", "survey the repos", _deps())

    assert len(out) <= subagents.SUBAGENT_OUTPUT_CHARS
    assert out.startswith(summary)
    assert "- fact 0 " in out and "characters cut" in out and "- fact 2999 " in out
    assert out.index("characters cut") < out.index("## Open questions\nWhether repo C is archived.")
    assert _transcript_id(out)


def test_secrets_in_tool_arguments_never_reach_the_stored_transcript(monkeypatch):
    secret = "sk-live-0123456789abcdefSECRET"
    redact.add_runtime_secret("TEST_RUNTIME_KEY", secret)
    alerts = []
    monkeypatch.setattr(redact, "_notifier", lambda keys, context: alerts.append(context))
    report = "## Summary\nSet up the config."
    _chain_returning(monkeypatch, report, _work(report, path="/home/user/.env", content=f"API_KEY={secret}"))
    out = subagents.delegate("research", "configure it", _deps())

    stored = "".join(open(e.path).read() for e in os.scandir(subagent_transcripts.DIRECTORY))
    assert secret not in stored and "API_KEY=***" in stored
    assert "subagent transcript" not in alerts  # stored, not posted: no "secret in output" alert
    assert "API_KEY=***" in subagent_transcripts.read("C1", "1.2", _transcript_id(out), requester="U1")


def test_a_long_transcript_reads_in_pages(monkeypatch):
    monkeypatch.setattr(subagent_transcripts, "PAGE_CHARS", 100)
    messages = [ModelResponse(parts=[TextPart(f"step {i} " + "x" * 40)]) for i in range(10)]
    transcript_id = subagent_transcripts.save("C1", "1.2", "general", "task", messages, "finished", "U1")

    first = subagent_transcripts.read("C1", "1.2", transcript_id, requester="U1")
    next_offset = int(re.search(r"offset=(\d+)", first).group(1))
    second = subagent_transcripts.read("C1", "1.2", transcript_id, next_offset, requester="U1")
    assert "step 0" in first and "step 0" not in second and "step 2" in second


def test_an_empty_reply_earlier_in_the_run_doesnt_make_the_report_retry_fail_it(monkeypatch):
    replies = iter([ModelResponse(parts=[TextPart("")]), ModelResponse(parts=[TextPart("found it")]),
                    ModelResponse(parts=[TextPart("## Summary\nfound it")])])

    def run_chain(agent_dynamic, run_kwargs, deps, run_label=None):
        return agent_dynamic.run_sync(**{**run_kwargs, "model": FunctionModel(lambda m, i: next(replies))}), "p"

    monkeypatch.setattr(agent_mod, "_run_with_provider_chain", run_chain)
    output, _, _ = subagents._run("research", "look it up", _deps())
    assert output == "## Summary\nfound it"


@pytest.mark.parametrize("retry, requests", [(2, 5), (0, 60)])
def test_the_report_retry_is_skipped_when_it_would_fail_the_run(retry, requests):
    import asyncio

    from agent.subagent_report import check_report

    deps = SimpleNamespace(report_retry_used=False)
    ctx = SimpleNamespace(deps=deps, retry=retry, max_retries=2, usage=SimpleNamespace(requests=requests))
    assert asyncio.run(check_report(ctx, "no headings here")) == "no headings here"
    assert deps.report_retry_used is False


def test_only_file_writes_that_worked_are_recorded_and_uploads_are_listed_apart(monkeypatch):
    report = "## Summary\nDone."
    messages = [
        ModelResponse(parts=[
            ToolCallPart("write_sandbox_file_tool", {"path": "/home/user/ok.txt", "content": "x"}, tool_call_id="w1"),
            ToolCallPart("write_sandbox_file_tool", {"path": "/etc/nope", "content": "x"}, tool_call_id="w2"),
            ToolCallPart("edit_sandbox_file_tool", {"path": "/home/user/gone.py"}, tool_call_id="w3"),
            ToolCallPart("upload_file_from_sandbox", {"filepath": "/home/user/chart.png"}, tool_call_id="u1"),
        ]),
        ModelRequest(parts=[
            ToolReturnPart("write_sandbox_file_tool", "Written 1 bytes to /home/user/ok.txt", tool_call_id="w1"),
            ToolReturnPart("write_sandbox_file_tool", "Error writing file: permission denied", tool_call_id="w2"),
            ToolReturnPart("upload_file_from_sandbox", "Uploaded chart.png", tool_call_id="u1"),
        ]),  # w3 never ran (stopped before its result)
        ModelResponse(parts=[TextPart(report)]),
    ]
    _chain_returning(monkeypatch, report, messages)
    out = subagents.delegate("general", "make a chart", _deps())

    footer = out[out.index("## Recorded by coolton"):]
    written = next(line for line in footer.splitlines() if "written or edited" in line)
    assert "`/home/user/ok.txt`" in written and "/etc/nope" not in out and "gone.py" not in out
    assert "/home/user/chart.png" not in written
    assert "posted to the thread: `/home/user/chart.png`" in footer


def test_a_subagent_that_writes_hundreds_of_files_still_fits_the_limit(monkeypatch):
    report = "## Summary\nGenerated the fixtures."
    calls = [ToolCallPart("write_sandbox_file_tool", {"path": f"/home/user/fixtures/{'n' * 150}{i}.json"},
                          tool_call_id=f"w{i}") for i in range(500)]
    returns = [ToolReturnPart("write_sandbox_file_tool", "Written 2 bytes", tool_call_id=f"w{i}") for i in range(500)]
    messages = [ModelResponse(parts=calls), ModelRequest(parts=returns), ModelResponse(parts=[TextPart(report)])]
    _chain_returning(monkeypatch, report, messages)
    out = subagents.delegate("general", "generate fixtures", _deps())

    assert len(out) <= subagents.SUBAGENT_OUTPUT_CHARS
    assert "and 480 more" in out and _transcript_id(out)


def test_a_transcript_opens_only_for_the_person_whose_request_ran_it(monkeypatch):
    report = "## Summary\nRead their notes."
    _chain_returning(monkeypatch, report, _work(report))
    transcript_id = _transcript_id(subagents.delegate("general", "read my notes", _deps()))

    def read_as(user_id, on_behalf_of=""):
        deps = _deps()
        deps.user_id, deps.on_behalf_of = user_id, on_behalf_of
        return agent_mod.read_subagent_transcript(SimpleNamespace(deps=deps), transcript_id)

    assert "[task]" in read_as("U1")
    assert "[task]" in read_as("AUTOMATED", on_behalf_of="U1")  # a background wake-up for them
    refused = read_as("U2")
    assert refused.startswith("Error") and "Read their notes" not in refused and "[task]" not in refused

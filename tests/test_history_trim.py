"""agent.history_trim: a turn's request is cut down to fit the model's window."""

from types import SimpleNamespace

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart

from agent.history_trim import KEEP_CHARS, KEEP_RECENT_MESSAGES, trim_to_window


def _turn(outputs: int, size: int) -> list:
    messages = [ModelRequest(parts=[UserPromptPart(content="do the thing")])]
    for i in range(outputs):
        messages.append(ModelResponse(parts=[ToolCallPart(tool_name="run", args={}, tool_call_id=f"c{i}")]))
        messages.append(ModelRequest(parts=[ToolReturnPart(tool_name="run", content=f"{i}:" + "x" * size, tool_call_id=f"c{i}")]))
    return messages


def ctx(window: int, overhead: int = 0):
    return SimpleNamespace(deps=SimpleNamespace(model_context_window=window, model_request_overhead=overhead))


def test_a_request_that_fits_is_left_alone():
    messages = _turn(10, 4_000)  # ~10k tokens
    assert trim_to_window(ctx(131_000), messages) is messages


def test_older_outputs_are_cut_oldest_first_until_it_fits_and_recent_ones_stay_whole():
    messages = _turn(20, 40_000)  # ~200k tokens of tool output
    out = trim_to_window(ctx(131_000, overhead=20_000), messages)
    from agent.observational_memory import _estimate_tokens

    assert _estimate_tokens(out) <= 131_000 * 0.85 - 20_000
    first_output = out[2].parts[0].content
    assert first_output.startswith("0:") and len(first_output) < KEEP_CHARS + 300 and "were cut" in first_output
    for message in out[-KEEP_RECENT_MESSAGES:]:
        for part in message.parts:
            if isinstance(part, ToolReturnPart):
                assert "were cut" not in part.content
    # Only what's sent changes: the stored messages are untouched.
    assert messages[2].parts[0].content == "0:" + "x" * 40_000


def test_no_window_known_means_no_trimming():
    messages = _turn(20, 40_000)
    assert trim_to_window(ctx(0), messages) is messages


def test_a_real_run_trims_the_request_but_stores_the_whole_output():
    from pydantic_ai import Agent
    from pydantic_ai.messages import TextPart
    from pydantic_ai.models.function import FunctionModel

    from agent.history_trim import RequestOnlyHistory

    big = "x" * 40_000
    sent = {}

    def model(messages, info):
        sent["outputs"] = [p.content for m in messages if isinstance(m, ModelRequest)
                           for p in m.parts if isinstance(p, ToolReturnPart)]
        return ModelResponse(parts=[TextPart("ok")])

    history = [ModelRequest(parts=[UserPromptPart(content="read the file")]),
               ModelResponse(parts=[ToolCallPart(tool_name="read_file", args={}, tool_call_id="c1")]),
               ModelRequest(parts=[ToolReturnPart(tool_name="read_file", content=big, tool_call_id="c1")]),
               ModelResponse(parts=[TextPart("done")])]
    for i in range(4):
        history += [ModelRequest(parts=[UserPromptPart(content=f"q{i}")]), ModelResponse(parts=[TextPart(f"a{i}")])]
    agent = Agent(FunctionModel(model), deps_type=SimpleNamespace, capabilities=[RequestOnlyHistory(trim_to_window)])
    result = agent.run_sync("next", message_history=history,
                            deps=SimpleNamespace(model_context_window=4_000, model_request_overhead=0))
    assert len(sent["outputs"][0]) < 1_000  # the request was cut to fit
    stored = [p.content for m in result.all_messages() if isinstance(m, ModelRequest)
              for p in m.parts if isinstance(p, ToolReturnPart)]
    assert stored == [big]  # the history that gets saved keeps everything

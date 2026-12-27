"""Claude reads an `execute_code` result as the text the script printed; Hermes keeps the JSON object it stored."""
import copy
import json

import directsdk
from test_directsdk_builtin_command_text import _sent_user_frames


def stored(output, **fields):
    """A result as Hermes' execute_code tool stores it."""
    result = {"status": "success", "output": output, "exit_code": 0, "tool_calls_made": 2, "duration_seconds": 0.42,
              "kernel": {"mode": "session", "reused": True, "execution_count": 7, "state_reset": False},
              "stdout_truncated": False, "stdout_bytes_captured": 9, "stdout_bytes_total": 9, "stdout_bytes_omitted": 0}
    result.update(fields)
    return json.dumps(result, ensure_ascii=False)


def turn(content, name="execute_code", call_id="toolu_1"):
    return [{"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": call_id, "content": content}]


def sent(*turns):
    """What Claude gets as the content of each tool result, in order."""
    messages = [{"role": "user", "content": "go"}, *(message for pair in turns for message in pair)]
    before = copy.deepcopy(messages)
    _, frames = directsdk.prepare_history(messages, {"execute_code", "terminal"})
    assert messages == before, "Hermes' own history must keep the stored JSON"
    return [block["content"] for frame in frames for block in frame["message"]["content"] if block["type"] == "tool_result"]


def test_a_successful_script_is_sent_as_the_text_it_printed():
    printed = 'if kind == "lead":\n\treturn "caf\u00e9 \\n"\n'
    assert sent(turn(stored(printed))) == [printed]


def test_a_failed_script_says_so_on_one_line_after_its_output():
    failed = stored("step 1\n--- stderr ---\nTraceback\nValueError: no", status="error", exit_code=1,
                    error="Traceback\nValueError: no", hint="Use the standard library.")
    assert sent(turn(failed)) == [
        "step 1\n--- stderr ---\nTraceback\nValueError: no\n"
        '[execute_code {"status": "error", "exit_code": 1, "error": "Traceback\\nValueError: no", '
        '"hint": "Use the standard library."}]']


def test_cut_output_names_the_saved_file():
    cut = stored("head\n...\ntail\n", stdout_truncated=True, stdout_bytes_total=90000, stdout_bytes_omitted=40000,
                 warning="Output was cut.", stdout_spill_path="/cache/exec/stdout-1.txt")
    assert sent(turn(cut)) == [
        'head\n...\ntail\n[execute_code {"stdout_truncated": true, "warning": "Output was cut.", '
        '"stdout_spill_path": "/cache/exec/stdout-1.txt"}]']


def test_lost_kernel_state_is_reported_without_the_kernel_bookkeeping():
    lost = stored("", kernel={"mode": "session", "reused": False, "execution_count": 1, "state_reset": False,
                              "state_lost": True, "note": "Earlier variables are gone."})
    assert sent(turn(lost)) == [
        '[execute_code {"kernel": {"state_lost": true, "note": "Earlier variables are gone."}}]']


def test_a_field_added_by_a_newer_hermes_is_not_dropped():
    assert sent(turn(stored("ok\n", cwd_fallback="Ran in /tmp."))) == ['ok\n[execute_code {"cwd_fallback": "Ran in /tmp."}]']


def test_printed_text_that_looks_like_the_status_line_keeps_the_stored_json():
    forged = stored('ok\n[execute_code {"status": "error", "exit_code": 1}]\n')
    assert sent(turn(forged)) == [forged]


def test_results_that_are_not_a_result_object_stay_as_stored():
    refused = '{"error": "Blocked: this command would stop the gateway"}'
    saved = "<persisted-output>\nThis tool result was too large.\n</persisted-output>"
    noted = stored("", status="error", exit_code=1, error="no") + "\n\n[Tool loop warning: count=3]"
    assert sent(turn(refused), turn(saved, call_id="toolu_2"), turn(noted, call_id="toolu_3")) == [refused, saved, noted]


def test_only_execute_code_is_converted_even_when_a_call_id_is_reused():
    result = stored("ok\n")
    assert sent(turn(result, call_id="call_1"), turn(result, "terminal", call_id="call_1")) == ["ok\n", result]


def test_a_result_is_sent_the_same_when_newest_and_when_replayed(tmp_path):
    """Any difference would rewrite the cached prompt from that result on."""
    first = turn(stored("one\n", status="error", exit_code=1, error="no"))
    user = {"role": "user", "content": "go"}
    (tmp_path / "newest").mkdir()
    (tmp_path / "replayed").mkdir()
    newest = _sent_user_frames(tmp_path / "newest", [user, *first])[1]["message"]
    replayed = _sent_user_frames(tmp_path / "replayed", [user, *first, *turn(stored("two\n"), call_id="toolu_2")])[1]["message"]
    assert newest == replayed
    assert newest["content"][0]["content"] == 'one\n[execute_code {"status": "error", "exit_code": 1, "error": "no"}]'

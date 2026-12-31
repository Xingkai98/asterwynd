"""chat.js readableErrorMessage / non-terminal queue_full contract."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

CHAT_JS = Path(__file__).parents[2] / "web" / "static" / "chat.js"

_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8').replace(/\r\n/g, '\n');
const match = src.match(/const ERROR_MESSAGES = (\{[\s\S]*?\});/);
if (!match) throw new Error('ERROR_MESSAGES not found');
function extractFn(name) {
  const start = src.indexOf('function ' + name);
  if (start < 0) throw new Error(name + ' not found');
  const end = src.indexOf('\n}\n', start);
  if (end < 0) throw new Error(name + ' end not found');
  return src.slice(start, end + 3);
}
const inputs = JSON.parse(process.argv[2]);
const context = {};
vm.createContext(context);
const code =
  'const ERROR_MESSAGES = ' + match[1] + ';\n' +
  extractFn('isQueueFullError') + '\n' +
  extractFn('isNonTerminalChatError') + '\n' +
  extractFn('readableErrorMessage') + '\n' +
  'const __inputs = ' + JSON.stringify(inputs) + ';\n' +
  'globalThis.__result = {' +
  ' errors: __inputs.errors.map(item => readableErrorMessage(item)),' +
  ' queueFull: __inputs.queueFull.map(item => isQueueFullError(item)),' +
  ' nonTerminal: __inputs.nonTerminal.map(item => isNonTerminalChatError(item)),' +
  ' queueFullText: ERROR_MESSAGES.queue_full,' +
  ' runInProgressText: ERROR_MESSAGES.run_in_progress' +
  '};';
vm.runInContext(code, context);
process.stdout.write(JSON.stringify(context.__result));
"""


@pytest.fixture(scope="module", autouse=True)
def _require_node():
    if shutil.which("node") is None:
        pytest.skip("node unavailable")


def _call(errors=None, queue_full=None, non_terminal=None):
    inputs = {
        "errors": errors or [],
        "queueFull": queue_full or [],
        "nonTerminal": non_terminal or [],
    }
    result = subprocess.run(
        ["node", "-e", _HARNESS, str(CHAT_JS), json.dumps(inputs)],
        check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return json.loads(result.stdout)


def test_readable_error_message_appends_detail():
    out = _call(errors=[
        {"message": "HTTPStatusError: 400", "detail": "provider body"},
        {"message": "only message"},
        {"code": "run_in_progress"},
        {"code": "queue_full"},
    ])
    errors = out["errors"]
    assert errors[0] == "HTTPStatusError: 400\nprovider body"
    assert errors[1] == "only message"
    assert errors[2] == "上一条消息仍在执行中，请稍候再发送。"
    assert errors[3] == "待处理消息队列已满，请等当前任务结束后再试。"


def test_is_queue_full_error_classification():
    out = _call(queue_full=[
        {"code": "queue_full"},
        {"code": "run_in_progress"},
        {},
        None,
        "bad",
        {"code": "QUEUE_FULL"},
    ])
    assert out["queueFull"] == [True, False, False, False, False, False]
    assert out["queueFullText"]
    assert out["runInProgressText"]


def test_non_terminal_chat_error_includes_busy_run_rejection():
    out = _call(non_terminal=[
        {"code": "queue_full"},
        {"code": "run_in_progress"},
        {"code": "model_error"},
        {},
        None,
    ])
    assert out["nonTerminal"] == [True, True, False, False, False]

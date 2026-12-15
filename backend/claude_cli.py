"""Run evidence-only reviews through the local Claude Code installation."""
import base64
import json
import os
import shutil
import signal
import subprocess
import tempfile
from functools import partial
from pathlib import Path

from . import codex_cli
from .codex_cli import CodexError, CodexTemporaryError


def installed():
    try:
        cli_path()
    except CodexError:
        return False
    return True


def cli_path():
    executable = shutil.which('claude')
    if not executable:
        raise CodexError('Claude Code CLI was not found on the QA Pilot server.')
    return executable


def _error(diagnostic):
    diagnostic = diagnostic.lower()
    if any(word in diagnostic for word in ('not logged in', '/login', '401', 'authentication failed', 'invalid api key')):
        return CodexError('Claude Code sign-in is required on the QA Pilot server.')
    if any(word in diagnostic for word in ('429', 'rate limit', 'usage limit', 'quota')):
        return CodexError('Claude Code reached its usage limit. Try again when the limit resets.')
    if any(word in diagnostic for word in ('unknown option', 'invalid option', 'unexpected argument')):
        return CodexError('Update Claude Code to a version that supports the required review settings.')
    if any(word in diagnostic for word in ('503', '502', '529', 'connection reset', 'service unavailable', 'overloaded')):
        return CodexTemporaryError('The Claude Code service could not complete the request. Try again later.')
    return CodexError('Claude Code stopped before returning a review.')


def _prompt(payload, image_path):
    evidence = 'Report evidence (JSON):\n' + json.dumps(payload, ensure_ascii=False)
    content = [{'type': 'text', 'text': evidence}]
    if image_path:
        try:
            image = Path(image_path)
            if image.stat().st_size > 5 * 1024 * 1024:
                raise CodexError('The report image is too large for Claude Code (maximum 5 MB).')
            image_data = image.read_bytes()
        except OSError:
            raise CodexError('The attached report image could not be read.') from None
        if image_data.startswith(b'\x89PNG\r\n\x1a\n'):
            mime = 'image/png'
        elif image_data.startswith(b'\xff\xd8\xff'):
            mime = 'image/jpeg'
        else:
            raise CodexError('Claude Code requires the report image to be PNG or JPEG.')
        content.append({'type': 'image', 'source': {'type': 'base64', 'media_type': mime,
                        'data': base64.b64encode(image_data).decode('ascii')}})
    return json.dumps({'type': 'user', 'session_id': '', 'parent_tool_use_id': None,
                       'message': {'role': 'user', 'content': content}}, ensure_ascii=False) + '\n'


def _result(events, schema):
    result = None
    try:
        if len(events) > 1_000_000:
            raise ValueError()
        for line in events.splitlines():
            event = json.loads(line)
            if event.get('type') == 'assistant':
                for block in event['message']['content']:
                    if block.get('type') in {'tool_use', 'server_tool_use'} and block.get('name') != 'StructuredOutput':
                        raise CodexError('Claude Code attempted a tool action outside this evidence-only review.')
            elif event.get('type') == 'result':
                if event.get('is_error') or event.get('subtype') != 'success':
                    raise _error(line)
                result = event.get('structured_output')
        if not isinstance(result, dict) or set(result) != set(schema['required']):
            raise ValueError()
        if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > 128_000:
            raise ValueError()
        return result
    except (ValueError, AttributeError, KeyError, TypeError):
        raise CodexError('Claude Code returned an incomplete or invalid review.') from None


def structured_call(payload, image_path, instructions, schema, timeout):
    executable = cli_path()
    with tempfile.TemporaryDirectory(prefix='qa-pilot-claude-') as root:
        command = [executable, '-p', '--restricted', '--no-chrome', '--disable-slash-commands',
                   '--no-session-persistence', '--tools', '', '--disallowedTools', 'mcp__*',
                   '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                   '--permission-mode', 'dontAsk', '--permission-prompts', 'none',
                   '--settings', '{"disableAllHooks":true,"disableClaudeAiConnectors":true}',
                   '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
                   '--system-prompt', instructions,
                   '--json-schema', json.dumps(schema, separators=(',', ':'))]
        env = {name: os.environ[name] for name in ('HOME', 'PATH', 'LANG', 'TMPDIR', 'SYSTEMROOT') if name in os.environ}
        prompt = _prompt(payload, image_path)
        try:
            with codex_cli.review_process(command, root, env, 'Claude Code') as process:
                try:
                    events, stderr = process.communicate(prompt, timeout=timeout)
                except subprocess.TimeoutExpired:
                    codex_cli.kill_group(process)
                    process.communicate()
                    raise CodexTemporaryError('Claude Code did not finish the review within the time limit.') from None
                if process.returncode:
                    if process.returncode == -signal.SIGKILL:
                        raise CodexError('The Claude Code review was interrupted.')
                    raise _error(stderr + events)
        except OSError:
            raise CodexError('QA Pilot could not start the local Claude Code CLI.') from None
    return _result(events, schema)


analyze = partial(codex_cli.analyze, runner=structured_call, provider='Claude Code')
call_typed = partial(codex_cli.call_typed, runner=structured_call, provider='Claude Code')
inspect_project = partial(codex_cli.inspect_project, runner=structured_call, provider='Claude Code')
continue_review = partial(codex_cli.continue_review, runner=structured_call, provider='Claude Code')
continue_review_with_source = partial(codex_cli.continue_review_with_source, runner=structured_call, provider='Claude Code')

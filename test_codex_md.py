import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('codex_md', Path(__file__).with_name('codex-md.py'))
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)

THREAD = '11111111-1111-4111-8111-111111111111'
FORK = '22222222-2222-4222-8222-222222222222'
PAGE = '33333333-3333-4333-8333-333333333333'


def entry(kind, payload, timestamp='2026-01-01T00:00:00Z'):
    return {'type': kind, 'timestamp': timestamp, 'payload': payload}


def message(role, text, text_type='input_text'):
    return {'type': 'message', 'role': role, 'content': [{'type': text_type, 'text': text}]}


def task(text, timestamp='2026-01-01T00:00:00Z'):
    return [
        entry('event_msg', {'type': 'task_started'}, timestamp),
        entry('response_item', message('user', '# AGENTS.md instructions for /project'), timestamp),
        entry('response_item', message('user', text), timestamp),
        entry('response_item', message('assistant', 'Answer: ' + text, 'output_text'), timestamp),
        entry('event_msg', {'type': 'task_complete'}, timestamp),
    ]


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.sessions = self.home / 'sessions'
        self.sessions.mkdir()

    def rollout(self, name, rows):
        path = self.sessions / name
        path.write_bytes(b''.join((json.dumps(row) + '\n').encode('utf-8') for row in rows))
        return path

    def meta(self, thread=THREAD, timestamp='2026-01-01T00:00:00Z', base=None):
        payload = {'id': thread, 'timestamp': timestamp, 'source': 'cli', 'history_mode': 'paginated'}
        if base is not None:
            payload['history_base'] = base
        return entry('session_meta', payload, timestamp)

    def base_reference(self, rows, thread=THREAD):
        inherited = rows[0]['payload'].get('history_base', {}).get('end_ordinal_exclusive', 0)
        return {
            'thread_id': thread,
            'end_ordinal_exclusive': inherited + len(rows),
            'end_byte_offset': len(b''.join((json.dumps(row) + '\n').encode('utf-8') for row in rows)),
        }

    def projection(self, rows):
        boundary = self.base_reference(rows)
        with contextlib.closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as connection:
            with connection:
                connection.execute(
                    'CREATE TABLE thread_history_projection_state '
                    '(thread_id TEXT, next_rollout_ordinal INTEGER, next_rollout_byte_offset INTEGER)'
                )
                connection.execute('INSERT INTO thread_history_projection_state VALUES (?, ?, ?)', (
                    THREAD, boundary['end_ordinal_exclusive'], boundary['end_byte_offset'],
                ))

    def test_paginated_same_thread_includes_completed_projected_turn(self):
        checkpoint = [self.meta()] + task('first')
        base_rows = checkpoint + task('second', '2026-01-02T00:00:00Z')
        base = self.rollout(f'rollout-base-{THREAD}.jsonl', base_rows)
        self.projection(base_rows)
        tail = self.rollout(f'rollout-tail-{THREAD}_{FORK}.jsonl', [
            self.meta(timestamp='2026-01-03T00:00:00Z', base=self.base_reference(checkpoint)),
        ] + task('third', '2026-01-03T00:00:00Z'))
        parser = exporter.SessionParser(tail)
        self.assertEqual(parser.source_paths, [base, tail])
        self.assertEqual(parser.get_turn_count(), 3)
        for text in ('first', 'second', 'third'):
            self.assertEqual(parser.to_markdown().count('Answer: ' + text), 1)
        parser.trim_to_live_context()
        self.assertEqual(parser.get_turn_count(), 3)
        parser.trim_to_last_n_turns(2)
        self.assertEqual(parser.get_turn_count(), 2)
        self.assertNotIn('Answer: first', parser.to_markdown())
        self.assertIn('Answer: second', parser.to_markdown())

    def test_fork_respects_checkpoint_even_with_later_projected_history(self):
        checkpoint = [self.meta()] + task('included')
        rows = checkpoint + task('excluded', '2026-01-02T00:00:00Z')
        self.rollout(f'rollout-base-{THREAD}.jsonl', rows)
        self.projection(rows)
        fork = self.rollout(f'rollout-fork-{FORK}.jsonl', [
            self.meta(FORK, '2026-01-03T00:00:00Z', self.base_reference(checkpoint)),
        ] + task('fork', '2026-01-03T00:00:00Z'))
        parser = exporter.SessionParser(fork)
        self.assertEqual(parser.get_turn_count(), 2)
        self.assertNotIn('Answer: excluded', parser.to_markdown())
        self.assertEqual(parser.metadata['id'], FORK)

    def test_chained_history_without_database(self):
        first_rows = [self.meta()] + task('first')
        self.rollout(f'rollout-first-{THREAD}.jsonl', first_rows)
        second_rows = [self.meta(timestamp='2026-01-02T00:00:00Z', base=self.base_reference(first_rows))]
        second_rows += task('second', '2026-01-02T00:00:00Z')
        self.rollout(f'rollout-second-{THREAD}_{FORK}.jsonl', second_rows)
        last = self.rollout(f'rollout-last-{THREAD}.jsonl', [
            self.meta(timestamp='2026-01-03T00:00:00Z', base=self.base_reference(second_rows, FORK)),
        ] + task('third', '2026-01-03T00:00:00Z'))
        parser = exporter.SessionParser(last)
        self.assertEqual(parser.get_turn_count(), 3)
        self.assertEqual(len(parser.source_paths), 3)

    def test_fork_rejects_ambiguous_root_and_page_boundaries(self):
        root_rows = [self.meta()] + task('rootx')
        root_rows[0]['payload']['padding'] = 'x' * 1500
        root = self.rollout(f'rollout-root-{THREAD}.jsonl', root_rows)
        page_rows = [self.meta(timestamp='2026-01-02T00:00:00Z',
                               base=self.base_reference(root_rows[:1]))] + task('wrong')
        page_rows[0]['payload']['padding'] = ''
        needed = (self.base_reference(root_rows)['end_byte_offset']
                  - self.base_reference(page_rows[:5])['end_byte_offset'])
        self.assertGreater(needed, 0)
        page_rows[0]['payload']['padding'] = 'x' * needed
        self.assertEqual(self.base_reference(root_rows)['end_byte_offset'],
                         self.base_reference(page_rows[:5])['end_byte_offset'])
        self.rollout(f'rollout-page-{THREAD}_{PAGE}.jsonl', page_rows)
        fork = self.rollout(f'rollout-fork-{FORK}.jsonl', [
            self.meta(FORK, '2026-01-03T00:00:00Z', self.base_reference(root_rows)),
        ] + task('fork'))
        with self.assertRaisesRegex(ValueError, 'Ambiguous base history'):
            exporter.SessionParser(fork)
        continuation = self.rollout(f'rollout-tail-{THREAD}_{FORK}.jsonl', [
            self.meta(THREAD, '2026-01-03T00:00:00Z', self.base_reference(root_rows)),
        ] + task('tail'))
        with self.assertRaisesRegex(ValueError, 'Ambiguous base history'):
            exporter.SessionParser(continuation)
        damaged_root = root_rows[:-1] + [dict(root_rows[-1], added='changed')]
        self.rollout(root.name, damaged_root)
        with self.assertRaisesRegex(ValueError, 'unverified exact base'):
            exporter.SessionParser(fork)
        self.projection(root_rows)
        self.rollout(root.name, root_rows[:1])
        with self.assertRaisesRegex(ValueError, 'unverified exact base'):
            exporter.SessionParser(fork)

    def test_legacy_fork_can_reference_later_page_by_root_id(self):
        first = [self.meta()] + task('first')
        root = self.rollout(f'rollout-first-{THREAD}.jsonl', first)
        second = [self.meta(timestamp='2026-01-02T00:00:00Z',
                            base=self.base_reference(first))] + task('second')
        page = self.rollout(f'rollout-second-{THREAD}_{PAGE}.jsonl', second)
        fork = self.rollout(f'rollout-fork-{FORK}.jsonl', [
            self.meta(FORK, '2026-01-03T00:00:00Z', self.base_reference(second)),
        ] + task('fork'))
        with self.assertRaisesRegex(ValueError, 'unverified exact base'):
            exporter.SessionParser(fork)
        self.projection(first)
        parser = exporter.SessionParser(fork)
        self.assertEqual(parser.source_paths, [root, page, fork])
        self.assertEqual(parser.get_turn_count(), 3)

    def test_broken_page_does_not_hide_usable_parent_in_browser(self):
        rows = [self.meta()] + task('parent')
        root = self.rollout(f'rollout-first-{THREAD}.jsonl', rows)
        broken = self.base_reference(rows)
        broken['end_byte_offset'] -= 1
        tail = self.rollout(f'rollout-second-{THREAD}_{PAGE}.jsonl', [
            self.meta(timestamp='2026-01-02T00:00:00Z', base=broken),
        ] + task('child'))
        with patch.object(exporter, 'SESSIONS_DIR', self.sessions):
            paths = {record.path for record in exporter.scan_sessions()}
        self.assertEqual(paths, {root, tail})

    def test_ambiguous_legacy_candidates_fail_closed(self):
        rows = [self.meta()] + task('first')
        self.rollout(f'rollout-first-{THREAD}_{FORK}.jsonl', rows)
        self.rollout(f'rollout-second-{THREAD}_{PAGE}.jsonl', rows)
        tail = self.rollout(f'rollout-tail-{FORK}.jsonl', [
            self.meta(FORK, '2026-01-03T00:00:00Z', self.base_reference(rows)),
        ] + task('tail'))
        with self.assertRaisesRegex(ValueError, 'Ambiguous base history'):
            exporter.SessionParser(tail)

    def test_missing_session_ids_do_not_enable_same_thread_projection(self):
        checkpoint = [self.meta()] + task('included')
        del checkpoint[0]['payload']['id']
        rows = checkpoint + task('excluded', '2026-01-02T00:00:00Z')
        self.rollout(f'rollout-base-{THREAD}.jsonl', rows)
        self.projection(rows)
        tail_meta = self.meta(timestamp='2026-01-03T00:00:00Z',
                              base=self.base_reference(checkpoint))
        del tail_meta['payload']['id']
        tail = self.rollout(f'rollout-tail-{FORK}.jsonl', [tail_meta] + task('tail'))
        parser = exporter.SessionParser(tail)
        self.assertEqual(parser.get_turn_count(), 2)
        self.assertNotIn('Answer: excluded', parser.to_markdown())

    def test_item_completed_dialog_fallback_and_mirrors(self):
        rows = [self.meta(), entry('event_msg', {'type': 'task_started'})]
        rows += [entry('event_msg', {'type': 'item_completed', 'item': {
            'type': 'UserMessage', 'content': [{'type': 'text', 'text': '新问题'}]}})]
        rows += [entry('event_msg', {'type': 'item_completed', 'item': {
            'type': 'AgentMessage', 'content': [{'type': 'Text', 'text': '新回答'}]}})]
        rows += [entry('turn_context', {}),
                 entry('response_item', message('assistant', '新回答', 'output_text')),
                 entry('event_msg', {'type': 'task_complete'})]
        path = self.rollout(f'rollout-{THREAD}.jsonl', rows)
        _, first_message, has_user = exporter.read_session_summary(path)
        self.assertEqual(first_message, '新问题')
        self.assertTrue(has_user)
        parser = exporter.SessionParser(path)
        self.assertEqual(parser.get_turn_count(), 1)
        self.assertEqual(sum(x.get('content') == '新问题' for x in parser.data), 1)
        self.assertEqual(sum(x.get('content') == '新回答' for x in parser.data), 1)

    def test_item_dialog_without_task_lifecycle_and_tool_barriers(self):
        rows = [self.meta(), entry('event_msg', {'type': 'item_completed', 'item': {
            'type': 'UserMessage', 'content': [{'type': 'text', 'text': 'question'}]}}),
            entry('turn_context', {}), entry('response_item', message('user', 'question')),
            entry('event_msg', {'type': 'item_completed', 'item': {
                'type': 'AgentMessage', 'text': 'same answer'}}),
            entry('response_item', {'type': 'function_call', 'name': 'exec_command',
                                    'call_id': 'tool', 'arguments': 'echo hi'}),
            entry('event_msg', {'type': 'agent_message', 'message': 'same answer'})]
        parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
        self.assertEqual(parser.get_turn_count(), 1)
        self.assertEqual(sum(x.get('content') == 'question' for x in parser.data), 1)
        self.assertEqual(sum(x.get('content') == 'same answer' for x in parser.data), 2)

    def test_item_and_response_with_same_id_pair_across_tool(self):
        rows = [self.meta(), entry('event_msg', {'type': 'task_started'}),
                entry('event_msg', {'type': 'item_completed', 'item': {
                    'type': 'AgentMessage', 'id': 'item-1',
                    'content': [{'type': 'Text', 'text': 'answer'}]}}),
                entry('response_item', {'type': 'function_call', 'name': 'exec_command',
                                        'call_id': 'tool', 'arguments': 'echo hi'}),
                entry('response_item', dict(message('assistant', 'answer', 'output_text'), id='item-1')),
                entry('event_msg', {'type': 'task_complete'})]
        parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
        self.assertEqual(sum(x.get('content') == 'answer' for x in parser.data), 1)
        answer_index = next(i for i, x in enumerate(parser.data) if x.get('content') == 'answer')
        tool_index = next(i for i, x in enumerate(parser.data) if x.get('type') == 'terminal_cmd')
        self.assertLess(answer_index, tool_index)

    def test_distinct_assistant_ids_with_same_text_are_preserved(self):
        for intervening in ([], [entry('turn_context', {})]):
            with self.subTest(intervening=bool(intervening)):
                rows = [self.meta(), entry('event_msg', {'type': 'task_started'}),
                        entry('event_msg', {'type': 'item_completed', 'item': {
                            'type': 'AgentMessage', 'id': 'first',
                            'content': [{'type': 'Text', 'text': 'same'}]}}),
                        *intervening,
                        entry('response_item', dict(message('assistant', 'same', 'output_text'), id='second')),
                        entry('event_msg', {'type': 'task_complete'})]
                parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
                self.assertEqual(sum(x.get('content') == 'same' for x in parser.data), 2)

    def test_mirrored_agent_id_survives_initial_message_without_id(self):
        rows = [self.meta(), entry('event_msg', {'type': 'task_started'}),
                entry('event_msg', {'type': 'agent_message', 'message': 'same'}),
                entry('event_msg', {'type': 'item_completed', 'item': {
                    'type': 'AgentMessage', 'id': 'first',
                    'content': [{'type': 'Text', 'text': 'same'}]}}),
                entry('response_item', dict(message('assistant', 'same', 'output_text'), id='second')),
                entry('event_msg', {'type': 'task_complete'})]
        parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
        self.assertEqual(sum(x.get('content') == 'same' for x in parser.data), 2)

    def test_invalid_inherited_ordinal_is_a_controlled_error(self):
        rows = [self.meta(base={'thread_id': THREAD, 'end_ordinal_exclusive': None,
                                'end_byte_offset': 1})]
        path = self.rollout(f'rollout-{FORK}.jsonl', rows)
        with self.assertRaisesRegex(ValueError, 'Invalid inherited history ordinal'):
            exporter._read_rollout_entries(path, (2, 100))

    def test_non_object_in_one_page_does_not_break_session_scan(self):
        rows = [self.meta()] + task('parent')
        root = self.rollout(f'rollout-first-{THREAD}.jsonl', rows)
        tail = self.rollout(f'rollout-second-{THREAD}_{PAGE}.jsonl', [
            self.meta(timestamp='2026-01-02T00:00:00Z', base=self.base_reference(rows)),
        ] + task('child') + [None])
        bad_timestamp = self.rollout(f'rollout-third-{THREAD}_{FORK}.jsonl', [
            self.meta(timestamp='2026-01-03T00:00:00Z', base=self.base_reference(rows)),
        ] + task('child') + [entry('event_msg', {'type': 'token_count'}, None)])
        other = self.rollout(f'rollout-other-{FORK}.jsonl', [self.meta(FORK)] + task('other'))
        with patch.object(exporter, 'SESSIONS_DIR', self.sessions):
            paths = {record.path for record in exporter.scan_sessions()}
        self.assertEqual(paths, {root, tail, bad_timestamp, other})
        with self.assertRaisesRegex(ValueError, 'non-object rollout entry'):
            exporter.SessionParser(tail)

    def test_scan_and_export_agree_on_filename_uuid_case(self):
        thread = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        rows = [self.meta(thread)] + task('first')
        root = self.rollout(f'rollout-first-{thread.upper()}.jsonl', rows)
        tail = self.rollout(f'rollout-second-{thread}_{PAGE}.jsonl', [
            self.meta(thread, '2026-01-02T00:00:00Z', self.base_reference(rows, thread)),
        ] + task('second'))
        with patch.object(exporter, 'SESSIONS_DIR', self.sessions):
            self.assertEqual({r.path for r in exporter.scan_sessions()}, {root, tail})
        with self.assertRaisesRegex(ValueError, 'Missing base history'):
            exporter.SessionParser(tail)

    def test_missing_base_fails_instead_of_exporting_partial_history(self):
        path = self.rollout(f'rollout-tail-{FORK}.jsonl', [
            self.meta(FORK, '2026-01-03T00:00:00Z', self.base_reference([self.meta()])),
        ] + task('partial'))
        with self.assertRaisesRegex(ValueError, 'Missing base history'):
            exporter.SessionParser(path)

    def test_fork_continuation_uses_inherited_ordinals_and_local_bytes(self):
        parent_rows = [self.meta()] + task('parent')
        parent = self.rollout(f'rollout-parent-{THREAD}.jsonl', parent_rows)
        fork_checkpoint = [self.meta(FORK, '2026-01-02T00:00:00Z', self.base_reference(parent_rows))]
        fork_checkpoint += task('fork first', '2026-01-02T00:00:00Z')
        fork_rows = fork_checkpoint + task('fork second', '2026-01-02T01:00:00Z')
        fork = self.rollout(f'rollout-fork-{FORK}.jsonl', fork_rows)
        boundary = self.base_reference(fork_rows, FORK)
        with contextlib.closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as connection:
            with connection:
                connection.execute(
                    'CREATE TABLE thread_history_projection_state '
                    '(thread_id TEXT, next_rollout_ordinal INTEGER, next_rollout_byte_offset INTEGER)'
                )
                connection.execute('INSERT INTO thread_history_projection_state VALUES (?, ?, ?)', (
                    FORK, boundary['end_ordinal_exclusive'], boundary['end_byte_offset'],
                ))
        tail = self.rollout(f'rollout-continuation-{FORK}.jsonl', [
            self.meta(FORK, '2026-01-03T00:00:00Z', self.base_reference(fork_checkpoint, FORK)),
        ] + task('continued', '2026-01-03T00:00:00Z'))
        parser = exporter.SessionParser(tail)
        self.assertEqual(parser.source_paths, [parent, fork, tail])
        self.assertEqual(parser.get_turn_count(), 4)
        for text in ('parent', 'fork first', 'fork second', 'continued'):
            self.assertEqual(parser.to_markdown().count('Answer: ' + text), 1)

    def test_boundary_checks_both_cumulative_ordinal_and_byte_offset(self):
        rows = [self.meta()] + task('first')
        path = self.rollout(f'rollout-{THREAD}.jsonl', rows)
        boundary = self.base_reference(rows)
        for limit in ((boundary['end_ordinal_exclusive'] + 1, boundary['end_byte_offset']),
                      (boundary['end_ordinal_exclusive'], boundary['end_byte_offset'] - 1)):
            with self.assertRaisesRegex(ValueError, 'expected ordinal/bytes'):
                exporter._read_rollout_entries(path, limit)

    def test_parse_error_waits_for_acknowledgement(self):
        output = io.StringIO()
        with patch.object(exporter, 'SessionParser', side_effect=ValueError('missing history')):
            with patch('builtins.input', return_value='') as acknowledge, contextlib.redirect_stdout(output):
                exporter.convert_files([Path('missing.jsonl')])
        acknowledge.assert_called_once()
        self.assertIn('Press Enter', acknowledge.call_args.args[0])
        self.assertIn('missing history', output.getvalue())

    def test_browser_groups_pages_and_preserves_filename_aliases(self):
        rows = [self.meta()] + task('first')
        self.rollout(f'rollout-first-{THREAD}.jsonl', rows)
        tail = self.rollout(f'rollout-second-{THREAD}_{FORK}.jsonl', [
            self.meta(timestamp='2026-01-02T00:00:00Z', base=self.base_reference(rows)),
        ] + task('second', '2026-01-02T00:00:00Z'))
        with patch.object(exporter, 'SESSIONS_DIR', self.sessions):
            records = exporter.scan_sessions()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].path, tail)
        self.assertTrue({THREAD, FORK}.issubset(records[0].aliases))

    def test_legacy_turns_and_rollback(self):
        rows = [self.meta(), entry('response_item', message('user', '# AGENTS.md instructions for /project'))]
        rows += [entry('event_msg', {'type': 'user_message', 'message': 'first'}),
                 entry('response_item', message('user', 'first'))]
        rows += [entry('response_item', message('assistant', 'Answer: first', 'output_text'))]
        rows += task('second')
        rows += [entry('event_msg', {'type': 'thread_rolled_back', 'num_turns': 1})]
        parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
        self.assertEqual(parser.get_turn_count(), 2)
        parser.trim_to_live_context()
        self.assertEqual(parser.get_turn_count(), 1)
        self.assertNotIn('Answer: second', parser.to_markdown())

    def test_compaction_keeps_assistant_text_and_tool_pairs(self):
        replacement = [message('user', 'retained'), message('assistant', 'retained answer', 'output_text'),
                       {'type': 'function_call', 'name': 'exec_command', 'call_id': 'call', 'arguments': '{"cmd":"echo retained"}'},
                       {'type': 'function_call_output', 'call_id': 'call', 'output': 'retained output'}]
        rows = [self.meta()] + task('discarded')
        rows += [entry('compacted', {'replacement_history': replacement})] + task('new')
        parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
        parser.trim_to_live_context()
        markdown = parser.to_markdown()
        self.assertNotIn('Answer: discarded', markdown)
        self.assertIn('retained answer', markdown)
        self.assertIn('retained output', markdown)
        self.assertEqual(parser.get_turn_count(), 2)

    def test_full_export_preserves_system_and_tool_output(self):
        system = ('system instructions ' * 100).strip()
        output = '\n'.join(f'line {i}' for i in range(20))
        rows = [self.meta(), entry('response_item', message('developer', system))]
        rows += [entry('response_item', {'type': 'function_call', 'name': 'exec_command', 'call_id': 'call', 'arguments': '{}'}),
                 entry('response_item', {'type': 'function_call_output', 'call_id': 'call', 'output': output})]
        parser = exporter.SessionParser(self.rollout(f'rollout-{THREAD}.jsonl', rows))
        self.assertIn(system, parser.to_markdown())
        self.assertIn(output, parser.to_markdown())
        self.assertNotIn('line 0\n', parser.to_markdown(output_cap=8))
        for key in ('A', '7'):
            keys = ['DOWN'] * (len(exporter.SECTION_DEFS) + 1) + ['RIGHT', key, 'Q']
            with patch.object(exporter, 'read_key', side_effect=keys), contextlib.redirect_stdout(io.StringIO()):
                settings = exporter.interactive_filter([parser])
            self.assertTrue(all(settings[0].values()))
            self.assertEqual(settings[1:], (False, 0, 0, 0, 0, 0))


if __name__ == '__main__':
    unittest.main()

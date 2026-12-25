"""資料種別・部分失敗・秘密情報の扱いを通信なしで確認する。"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

spec = importlib.util.spec_from_file_location('source_sync', Path(__file__).resolve().parents[1] / 'src/sync.py')
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class SyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(sync.asyncio, 'sleep', AsyncMock())
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def client(self, results, ids=('a',)):
        sources = [SimpleNamespace(id=id_, drive_document_id='drive') for id_ in ids]
        return SimpleNamespace(sources=SimpleNamespace(list=AsyncMock(return_value=sources), refresh=AsyncMock(side_effect=results)))

    async def test_transient_failure_retries_only_failed_source(self):
        client = self.client([None, RuntimeError('private-token'), None], ('a', 'b'))
        with self.assertLogs(sync.logger) as logs:
            counts = await sync.refresh_sources(client, 'notebook')
        self.assertEqual((counts['refreshed'], counts['failed']), (2, 0))
        self.assertEqual([call.args[1] for call in client.sources.refresh.await_args_list], ['a', 'b', 'b'])
        self.sleep.assert_awaited_once_with(30)
        self.assertNotIn('private-token', str(logs.output))

    async def test_gives_up_after_two_retries(self):
        client = self.client([RuntimeError()] * 5)
        with self.assertLogs(sync.logger):
            counts = await sync.refresh_sources(client, 'notebook')
        self.assertEqual((counts['refreshed'], counts['failed']), (0, 1))
        self.assertEqual(client.sources.refresh.await_count, 3)

    async def test_auth_and_permission_errors_are_not_retried(self):
        for code in (3, 7, 16):
            error = RuntimeError()
            error.rpc_code = code
            client = self.client([error] * 3)
            with self.assertLogs(sync.logger):
                counts = await sync.refresh_sources(client, 'notebook')
            self.assertEqual(counts['failed'], 1)
            self.assertEqual(client.sources.refresh.await_count, 1)
        self.sleep.assert_not_awaited()

    async def test_no_retry_past_deadline(self):
        client = self.client([RuntimeError()] * 3)
        with patch.object(sync, 'RETRY_DEADLINE', 0), self.assertLogs(sync.logger):
            counts = await sync.refresh_sources(client, 'notebook')
        self.assertEqual(counts['failed'], 1)
        self.assertEqual(client.sources.refresh.await_count, 1)

    async def test_drive_pdf_included_uploads_web_and_youtube_skipped(self):
        sources = [SimpleNamespace(id=str(i), drive_document_id='drive' if i < 3 else None) for i in range(6)]
        client = SimpleNamespace(sources=SimpleNamespace(list=AsyncMock(return_value=sources), refresh=AsyncMock(return_value=None)))
        counts = await sync.refresh_sources(client, 'notebook')
        self.assertEqual(counts, dict(total=6, refreshed=3, skipped=3, excluded=0, failed=0))
        self.assertEqual(client.sources.refresh.await_count, 3)

    async def test_exclusion_skips_only_requested_ids_without_deleting_sources(self):
        sources = [SimpleNamespace(id=id_, drive_document_id='drive') for id_ in ('old-growth', 'hotel-review', 'new-growth')]
        client = SimpleNamespace(sources=SimpleNamespace(list=AsyncMock(return_value=sources), refresh=AsyncMock(return_value=None), delete=AsyncMock()))
        counts = await sync.refresh_sources(client, 'notebook', {'old-growth', 'hotel-review'})
        self.assertEqual(counts, dict(total=3, refreshed=1, skipped=0, excluded=2, failed=0))
        client.sources.refresh.assert_awaited_once_with('notebook', 'new-growth')
        client.sources.delete.assert_not_awaited()

    async def test_partial_failure_count_and_safe_log(self):
        source = SimpleNamespace(id='source-id', drive_document_id='secret-drive-id')
        client = SimpleNamespace(sources=SimpleNamespace(list=AsyncMock(return_value=[source]), refresh=AsyncMock(side_effect=RuntimeError('private-token'))))
        with self.assertLogs(sync.logger) as logs:
            counts = await sync.refresh_sources(client, 'notebook')
        self.assertEqual(counts['failed'], 1)
        self.assertNotIn('private-token', str(logs.output))
        self.assertNotIn('secret-drive-id', str(logs.output))

    async def test_unknown_metadata_fails_instead_of_skip(self):
        client = SimpleNamespace(sources=SimpleNamespace(list=AsyncMock(return_value=[SimpleNamespace(id='id')])))
        with self.assertRaisesRegex(RuntimeError, 'METADATA_UNSUPPORTED'):
            await sync.refresh_sources(client, 'notebook')


class ExitTests(unittest.TestCase):
    def test_failure_exit(self):
        with patch.object(sync, 'sync', AsyncMock(side_effect=RuntimeError('private-token'))):
            self.assertEqual(sync.main(), 1)

class FailureCodeTests(unittest.TestCase):
    def test_structured_codes_only(self):
        for rpc_code, expected in [(7, 'permission_denied'), ('3', 'invalid_argument'), (16, 'auth'), (99, 'unknown')]:
            error = RuntimeError('private-token')
            error.rpc_code = rpc_code
            self.assertEqual(sync.failure_code(error), expected)
        self.assertEqual(sync.failure_code(TimeoutError('private-token')), 'timeout')
        self.assertEqual(sync.failure_code(RuntimeError('permission denied private-token')), 'unknown')

    def test_partial_failure_exits_nonzero_through_main(self):
        import sys
        from unittest.mock import Mock
        source = SimpleNamespace(id='source-id', drive_document_id='drive-id')
        client = SimpleNamespace(sources=SimpleNamespace(list=AsyncMock(return_value=[source]), refresh=AsyncMock(side_effect=RuntimeError('private-token'))))
        context = AsyncMock()
        context.__aenter__.return_value = client
        factory = Mock(return_value=context)
        module = SimpleNamespace(NotebookLMClient=SimpleNamespace(from_storage=factory))
        with patch.object(sync.asyncio, 'sleep', AsyncMock()), patch.dict(sys.modules, {'notebooklm': module}), patch.dict(sync.os.environ, {'NOTEBOOKLM_STORAGE_JSON': '{}', 'NOTEBOOKLM_NOTEBOOK_ID': 'notebook'}):
            self.assertEqual(sync.main(), 1)
        self.assertFalse(Path(factory.call_args.kwargs['path']).exists())


class SdkLoggingTests(unittest.TestCase):
    def test_import_logging_reset_cannot_expose_sdk_exception(self):
        import builtins
        import contextlib
        import io
        import logging
        from unittest.mock import Mock
        sdk = logging.getLogger('notebooklm')
        child = logging.getLogger('notebooklm._rpc_executor')
        saved = (sdk.level, sdk.handlers[:], sdk.propagate, child.level)
        original_import = builtins.__import__
        output = io.StringIO()

        def factory(**kwargs):
            child.setLevel(logging.ERROR)
            child.error('private-sdk-exception')
            raise RuntimeError('private-sdk-exception')

        def importing(name, *args, **kwargs):
            if name == 'notebooklm':
                sdk.setLevel(logging.WARNING)
                sdk.handlers[:] = [logging.StreamHandler()]
                sdk.propagate = True
                return SimpleNamespace(NotebookLMClient=SimpleNamespace(from_storage=Mock(side_effect=factory)))
            return original_import(name, *args, **kwargs)

        try:
            with contextlib.redirect_stderr(output), patch.object(builtins, '__import__', side_effect=importing), patch.dict(sync.os.environ, {'NOTEBOOKLM_STORAGE_JSON': '{}', 'NOTEBOOKLM_NOTEBOOK_ID': 'notebook'}), self.assertLogs(sync.logger) as own_logs:
                self.assertEqual(sync.main(), 1)
            self.assertNotIn('private-sdk-exception', output.getvalue())
            self.assertNotIn('private-sdk-exception', str(own_logs.output))
            self.assertTrue(any('SOURCE_SYNC_FAILED' in line for line in own_logs.output))
        finally:
            sdk.setLevel(saved[0])
            sdk.handlers[:] = saved[1]
            sdk.propagate = saved[2]
            child.setLevel(saved[3])

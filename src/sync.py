"""Driveに接続した資料だけを更新し、部分失敗を失敗として返す。"""
import asyncio
import logging
import os
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 同じ資料が設定変更なしで約2分後に成功した実績がある。間を空けて最大2回だけやり直す。
RETRY_WAITS = (30, 90)
# 認証・権限・指定の誤りは待っても直らないため、やり直さない。
RETRYABLE_CODES = {'unknown', 'timeout'}
# workflowの上限10分に達すると失敗通知も出ない。開始から5分を過ぎたら、やり直しを始めない。
RETRY_DEADLINE = 300


def failure_code(error):
    """例外本文を出さず、構造化コードと例外型だけで分類する。"""
    code = str(getattr(error, 'rpc_code', ''))
    if code == '7':
        return 'permission_denied'
    if code == '3':
        return 'invalid_argument'
    names = {cls.__name__ for cls in type(error).__mro__}
    if code == '16' or names & {'AuthError', 'AuthenticationError', 'HeadlessReauthError'}:
        return 'auth'
    if isinstance(error, TimeoutError) or names & {'TimeoutException', 'TimeoutError'}:
        return 'timeout'
    return 'unknown'


async def refresh_sources(client, notebook_id, excluded_source_ids=()):
    sources = await client.sources.list(notebook_id)
    excluded_source_ids = set(excluded_source_ids)
    started = time.monotonic()
    pending = []
    counts = dict(total=len(sources), refreshed=0, skipped=0, excluded=0, failed=0)
    for source in sources:
        # 更新だけを除外する。資料の削除や回答で使う資料の選択は変更しない。
        if source.id in excluded_source_ids:
            counts['excluded'] += 1
            continue
        if not hasattr(source, 'drive_document_id'):
            raise RuntimeError('SOURCE_METADATA_UNSUPPORTED')
        if not source.drive_document_id:
            counts['skipped'] += 1
            continue
        pending.append(source.id)
    for wait in (*RETRY_WAITS, None):
        retry = []
        for source_id in pending:
            try:
                await client.sources.refresh(notebook_id, source_id)
                counts['refreshed'] += 1
            except Exception as error:
                code = failure_code(error)
                # 例外本文・タイトル・Drive IDには機密情報が含まれ得る。
                if (wait is not None and code in RETRYABLE_CODES
                        and time.monotonic() - started + wait < RETRY_DEADLINE):
                    logger.warning('SOURCE_REFRESH_RETRY source_id=%s code=%s', source_id, code)
                    retry.append(source_id)
                else:
                    counts['failed'] += 1
                    logger.error('SOURCE_REFRESH_FAILED source_id=%s code=%s', source_id, code)
        if not retry:
            break
        pending = retry
        await asyncio.sleep(wait)
    logger.info('SOURCE_SYNC_COUNTS %s', counts)
    return counts


async def sync():
    from notebooklm import NotebookLMClient
    # SDKはimport時に独自handlerとWARNINGを再設定するため、import後に抑制する。
    # 子loggerからの伝播とrootへの二重出力も止め、安全な自前の結果だけを残す。
    for name in ('notebooklm', 'httpx', 'httpcore'):
        sdk_logger = logging.getLogger(name)
        sdk_logger.setLevel(logging.CRITICAL + 1)
        sdk_logger.handlers[:] = [logging.NullHandler()]
        sdk_logger.propagate = False
    with tempfile.TemporaryDirectory() as directory:
        storage = Path(directory) / 'storage.json'
        storage.write_text(os.environ['NOTEBOOKLM_STORAGE_JSON'])
        storage.chmod(0o600)
        async with NotebookLMClient.from_storage(path=str(storage)) as client:
            excluded = {value.strip() for value in os.environ.get('NOTEBOOKLM_SYNC_EXCLUDED_SOURCE_IDS', '').split(',') if value.strip()}
            counts = await refresh_sources(client, os.environ['NOTEBOOKLM_NOTEBOOK_ID'], excluded)
    if counts['failed']:
        raise RuntimeError('SOURCE_SYNC_PARTIAL_FAILURE')
    return counts


def main():
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(message)s')
    logger.setLevel(logging.INFO)
    try:
        asyncio.run(sync())
        return 0
    except Exception:
        logger.error('SOURCE_SYNC_FAILED')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

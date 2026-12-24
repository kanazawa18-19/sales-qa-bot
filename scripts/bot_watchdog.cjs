// 未完了runがある限り触らない。競合による二重稼働をbot.ymlの共通実行枠で防ぐ。
const ACTIVE_STATUSES = ['in_progress', 'queued', 'pending', 'waiting', 'requested'];
// GitHub側で固着し、取消も削除もできない順番待ちrunが実在した（2026-12-08）。
// 1時間を超えた順番待ちは数えない。実行中と時刻不明は必ず未完了として扱う。
const STUCK_WAIT_MS = 60 * 60 * 1000;
const isStuck = (status, run) => status !== 'in_progress' &&
  Date.now() - Date.parse(run.run_started_at || run.created_at) > STUCK_WAIT_MS;

module.exports = async function recover({github, context, core}) {
  if (context.ref !== 'refs/heads/main') throw new Error('MAIN_ONLY');
  const target = {...context.repo, workflow_id: 'bot.yml'};
  for (const status of ACTIVE_STATUSES) {
    const {data} = await github.rest.actions.listWorkflowRuns({
      ...target, branch: 'main', status, per_page: 100,
    });
    // 不明な応答を「停止」と解釈しない。本文や認証値をログへ出さない。
    if (!Number.isInteger(data?.total_count) || data.total_count < 0 ||
        !Array.isArray(data.workflow_runs) ||
        (data.total_count === 0) !== (data.workflow_runs.length === 0)) {
      throw new Error('BOT_STATE_UNKNOWN');
    }
    const stuck = data.workflow_runs.filter((run) => isStuck(status, run)).length;
    if (stuck > 0) core.info(`BOT_STUCK_RUN_IGNORED status=${status} count=${stuck}`);
    // 取得できなかった残りがあれば、差が残るため未完了として扱う。
    if (data.total_count > stuck) {
      core.info(`BOT_RECOVERY_SKIPPED status=${status}`);
      return 'skipped';
    }
  }
  // 準備失敗・異常終了の直後は、GASから要求されても30分待つ。
  const {data: history} = await github.rest.actions.listWorkflowRuns({
    ...target, branch: 'main', status: 'failure', per_page: 1,
  });
  if (!Number.isInteger(history?.total_count) || !Array.isArray(history.workflow_runs) ||
      (history.total_count === 0) !== (history.workflow_runs.length === 0)) {
    throw new Error('BOT_HISTORY_UNKNOWN');
  }
  const last = history.workflow_runs[0];
  if (last && last.conclusion !== 'success') {
    const ended = Date.parse(last.updated_at);
    if (!Number.isFinite(ended)) throw new Error('BOT_HISTORY_UNKNOWN');
    if (Date.now() - ended < 30 * 60 * 1000) {
      core.info('BOT_RECOVERY_COOLDOWN');
      return 'cooldown';
    }
  }
  // 結果不明のPOSTをこの実行内で再送しない。次の定期確認で状態を読み直す。
  await github.rest.actions.createWorkflowDispatch({...target, ref: 'main'});
  core.info('BOT_RECOVERY_REQUESTED');
  return 'requested';
};

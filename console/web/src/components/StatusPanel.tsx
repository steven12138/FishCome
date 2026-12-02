import { useState } from 'react';
import { twin, twinBase, clock, ACTION_LABELS, type TwinInbox } from '../lib/twin';
import { errText, useInterval } from './ui';

const num = (v: number, quiet: number, calls: number) => (quiet === calls && !v ? '—' : v.toLocaleString());
const hitRate = (hit: number, miss: number) => (hit + miss ? `${Math.round((hit / (hit + miss)) * 100)}%` : '—');
const usd = (v: number | null) => (v == null ? '—' : `$${v.toFixed(4)}`);
const ago = (ts: number) => {
	if (!ts) return '从未';
	const s = Math.round(Date.now() / 1000 - ts);
	return s < 60 ? `${s} 秒前` : `${Math.round(s / 60)} 分钟前`;
};
const BY: Record<string, string> = { owner: '你', timeout: '超时', auto: '切换为自动' };
const card = 'rounded-2xl border border-base-100 p-4 dark:border-base-850';

export default function StatusPanel({ inbox }: { inbox: TwinInbox | null }) {
	const [status, setStatus] = useState<any>(null);
	const [usage, setUsage] = useState<any>(null);
	const [usageDays, setUsageDays] = useState(1);
	const [error, setError] = useState('');
	const [usageError, setUsageError] = useState('');

	useInterval(async () => {
		try {
			setStatus(await twin.status());
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	}, 3000);
	useInterval(
		async () => {
			try {
				setUsage(await twin.usage(usageDays));
				setUsageError('');
			} catch (e) {
				setUsageError(errText(e));
			}
		},
		30000,
		[usageDays]
	);

	return (
		<div className="mx-auto grid max-w-4xl gap-4 p-4 text-sm md:grid-cols-2">
			{error && <div className="text-red-500 md:col-span-2">{error}</div>}
			{status && (
				<>
					<section className={card}>
						<h3 className="mb-2 font-medium">运行</h3>
						<dl className="grid grid-cols-[7rem_1fr] gap-y-1 text-xs">
							<dt className="text-base-500">桥接</dt>
							<dd>{twinBase() || location.origin}</dd>
							<dt className="text-base-500">发送模式</dt>
							<dd className={status.dry_run ? 'text-emerald-600' : 'text-red-600'}>
								{status.preview_only ? '在微信里手动发送' : status.dry_run ? '预览（需要你批准）' : '自动发送'}
							</dd>
							<dt className="text-base-500">本人称呼</dt>
							<dd>{status.owner_name}</dd>
							<dt className="text-base-500">模型</dt>
							<dd>
								{status.llm.backend} · {status.llm.model || '默认'}
								{status.llm.effort ? ` · ${status.llm.effort}` : ''}
							</dd>
							<dt className="text-base-500">接管时长</dt>
							<dd>{status.takeover_minutes} 分钟</dd>
							<dt className="text-base-500">新消息等你</dt>
							<dd>{status.confirm_seconds ? `${status.confirm_seconds} 秒，超时交给 agent` : '不等待'}</dd>
							<dt className="text-base-500">群聊模式</dt>
							<dd>
								{status.groups.mode}（阈值 {status.groups.threshold}）
							</dd>
							<dt className="text-base-500">活跃会话</dt>
							<dd>{status.sessions}</dd>
							{status.attention && (
								<>
									<dt className="text-base-500">等待查看</dt>
									<dd>{status.attention.queue.length} 个会话</dd>
									<dt className="text-base-500">兴趣</dt>
									<dd>{status.interests?.join('、') || '待积累'}</dd>
								</>
							)}
							<dt className="text-base-500">已运行</dt>
							<dd>{Math.round(status.uptime / 60)} 分钟</dd>
						</dl>
					</section>

					<section className={`${card} md:col-span-2`}>
						<h3 className="mb-2 flex items-center gap-2 font-medium">
							Token 用量
							<span className="text-xs font-normal text-base-500">近 {usageDays} 天 · 按实际答话的 API</span>
							<span className="ml-auto flex gap-1">
								{[1, 7, 30].map((d) => (
									<button
										key={d}
										className={`rounded px-1.5 py-0.5 text-[11px] ${usageDays === d ? 'bg-base-200 dark:bg-base-800' : 'text-base-400'}`}
										onClick={() => setUsageDays(d)}
									>
										{d} 天
									</button>
								))}
							</span>
						</h3>
						{usageError ? (
							<div className="text-xs text-red-500">{usageError}</div>
						) : usage?.providers?.length ? (
							<>
								<div className="overflow-x-auto">
									<table className="w-full text-xs">
										<thead>
											<tr className="border-b border-base-100 text-base-400 dark:border-base-850">
												<th className="py-1 text-left font-normal">服务商 / 模型</th>
												<th className="py-1 text-right font-normal">调用</th>
												<th className="py-1 text-right font-normal">输入</th>
												<th className="py-1 text-right font-normal">缓存命中</th>
												<th className="py-1 text-right font-normal">未命中</th>
												<th className="py-1 text-right font-normal">输出</th>
												<th className="py-1 text-right font-normal">命中率</th>
												<th className="py-1 text-right font-normal">估算</th>
											</tr>
										</thead>
										<tbody>
											{usage.providers.map((row: any) => (
												<tr key={row.provider + '/' + row.model} className="border-b border-base-100 last:border-0 dark:border-base-850">
													<td className="py-1.5">
														{row.provider}/<span className="text-base-500">{row.model || '默认'}</span>
													</td>
													<td className="py-1.5 text-right">{row.calls}</td>
													<td className="py-1.5 text-right">{num(row.prompt, row.quiet, row.calls)}</td>
													<td className="py-1.5 text-right">{num(row.hit, row.quiet, row.calls)}</td>
													<td className="py-1.5 text-right">{num(row.miss, row.quiet, row.calls)}</td>
													<td className="py-1.5 text-right">{num(row.completion, row.quiet, row.calls)}</td>
													<td className="py-1.5 text-right">{hitRate(row.hit, row.miss)}</td>
													<td className="py-1.5 text-right">{usd(row.usd)}</td>
												</tr>
											))}
										</tbody>
									</table>
								</div>
								<div className="mt-2 text-[11px] text-base-400">
									DeepSeek 自动前缀缓存，命中越高越省；估算按公开价，仅供参考。CLI 后端不上报 token，只计调用次数。
								</div>
							</>
						) : (
							<div className="text-xs text-base-400">这段时间还没有模型调用。</div>
						)}
					</section>

					{(status.channels ?? []).map((ch: any) => (
						<section key={ch.name} className={card}>
							<h3 className="mb-2 flex items-center gap-2 font-medium">
								{ch.name}
								<span className={`size-2 rounded-full ${ch.ready ? 'bg-emerald-500' : 'bg-amber-500'}`}></span>
								<span className="text-xs font-normal text-base-500">{ch.ready ? '已接入' : ch.error ? '等待重连' : '启动中'}</span>
							</h3>
							<dl className="grid grid-cols-[7rem_1fr] gap-y-1 text-xs">
								{ch.preview_only && (
									<>
										<dt className="text-base-500">收件来源</dt>
										<dd>桌面通知 · 仅预览</dd>
										{!!ch.unresolved_titles?.length && (
											<>
												<dt className="text-base-500">未匹配的通知</dt>
												<dd>{ch.unresolved_titles.map((n: any) => n.title).join('、')}</dd>
											</>
										)}
									</>
								)}
								{ch.focused !== undefined && (
									<>
										<dt className="text-base-500">微信在前台</dt>
										<dd>{ch.focused ? '是（agent 暂停，发送会被拒绝）' : '否'}</dd>
									</>
								)}
								{ch.last_poll !== undefined && (
									<>
										<dt className="text-base-500">上次轮询</dt>
										<dd>{ago(ch.last_poll)}</dd>
									</>
								)}
								{ch.error && (
									<>
										<dt className="text-base-500">连接错误</dt>
										<dd className="text-red-500">{ch.error}</dd>
									</>
								)}
								{ch.last_recovery && (
									<>
										<dt className="text-base-500">最近重连</dt>
										<dd>{ago(ch.last_recovery)}</dd>
									</>
								)}
								{!!Object.keys(ch.unreadable ?? {}).length && (
									<>
										<dt className="text-base-500">正在重读</dt>
										<dd>
											{Object.entries(ch.unreadable)
												.map(([name, attempts]) => `${name}（${attempts} 次）`)
												.join('、')}
										</dd>
									</>
								)}
								<dt className="text-base-500">配置的会话</dt>
								<dd>{(ch.configured ?? []).join('、') || '无'}</dd>
								<dt className="text-base-500">已解析</dt>
								<dd>{(ch.chats ?? []).map((c: { title: string }) => c.title).join('、') || '无'}</dd>
							</dl>
						</section>
					))}
				</>
			)}

			{!!status?.errors?.length && (
				<section className="rounded-2xl border border-red-200 p-4 md:col-span-2 dark:border-red-900">
					<h3 className="mb-2 font-medium text-red-600 dark:text-red-400">agent 出错（24 小时内）</h3>
					{status.errors.map((e: any, i: number) => (
						<div key={i} className="border-b border-base-100 py-1.5 text-xs last:border-0 dark:border-base-850">
							<span className="text-base-400">{clock(e.ts)}</span>
							<span className="ml-2">
								{e.channel}/{e.chat}
							</span>
							<span className="ml-2 font-medium">{e.type}</span>
							<div className="mt-0.5 break-words text-base-600 dark:text-base-300">{e.message}</div>
						</div>
					))}
					<div className="mt-2 text-[11px] text-base-400">
						点进相关会话的决策链可看发送结果。遇到草稿冲突，先处理微信输入框里的内容。回执未确认时，先核对微信里是否已经发出。
					</div>
				</section>
			)}

			<section className={`${card} md:col-span-2`}>
				<h3 className="mb-2 font-medium">最近的接管决定</h3>
				{inbox?.takeover?.history?.length ? (
					<table className="w-full text-xs">
						<tbody>
							{[...inbox.takeover.history].reverse().map((h) => (
								<tr key={h.id} className="border-b border-base-100 dark:border-base-850">
									<td className="py-1 text-base-400">{clock(h.ts)}</td>
									<td className="py-1">{h.title}</td>
									<td className="py-1">{h.action === 'scheduled' ? '排队查看' : ACTION_LABELS[h.action] ?? h.action}</td>
									<td className="py-1 text-base-500">{BY[h.by] ?? h.by}</td>
									<td className="py-1 text-base-400">{h.messages} 条</td>
								</tr>
							))}
						</tbody>
					</table>
				) : (
					<div className="text-xs text-base-400">预览模式的私聊会先询问，自动模式直接交给 agent。</div>
				)}
			</section>
		</div>
	);
}

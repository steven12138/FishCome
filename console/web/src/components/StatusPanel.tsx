// Status at a glance: tiles on top (sending, WeChat, models, today's usage), then how it runs, which
// model does what, each channel, usage per API, recent errors and takeover decisions.
import { useState, type ReactNode } from 'react';
import { twin, twinBase, refreshTwin, setTab, clock, ACTION_LABELS, type TwinInbox, type TwinModelRow } from '../lib/twin';
import { errText, useInterval } from './ui';

const num = (v: number, quiet: number, calls: number) => (quiet === calls && !v ? '—' : v.toLocaleString());
const hitRate = (hit: number, miss: number) => (hit + miss ? `${Math.round((hit / (hit + miss)) * 100)}%` : '—');
const usd = (v: number | null) => (v == null ? '—' : `$${v.toFixed(4)}`);
const ago = (ts: number) => {
	if (!ts) return '从未';
	const s = Math.round(Date.now() / 1000 - ts);
	return s < 60 ? `${s} 秒前` : s < 3600 ? `${Math.round(s / 60)} 分钟前` : `${Math.round(s / 3600)} 小时前`;
};
const uptime = (seconds: number) => {
	const m = Math.round(seconds / 60);
	return m < 60 ? `${m} 分钟` : m < 1440 ? `${Math.floor(m / 60)} 小时 ${m % 60} 分` : `${Math.floor(m / 1440)} 天 ${Math.floor((m % 1440) / 60)} 小时`;
};
const BY: Record<string, string> = { owner: '你', timeout: '超时', auto: '切换为自动' };
const card = 'rounded-2xl border border-base-100 p-4 dark:border-base-850';

function Tile({ label, children, sub, tone = '' }: { label: string; children: ReactNode; sub?: ReactNode; tone?: string }) {
	return (
		<div className={card}>
			<div className="text-xs text-base-500">{label}</div>
			<div className={`mt-1 truncate text-base font-medium ${tone}`}>{children}</div>
			{sub && <div className="mt-0.5 truncate text-xs text-base-400">{sub}</div>}
		</div>
	);
}

function Rows({ rows }: { rows: [string, ReactNode][] }) {
	return (
		<dl className="grid grid-cols-[7rem_1fr] gap-y-1.5 text-[13px]">
			{rows.map(([k, v]) => (
				<div key={k} className="contents">
					<dt className="text-base-500">{k}</dt>
					<dd className="min-w-0 break-words">{v}</dd>
				</div>
			))}
		</dl>
	);
}

export default function StatusPanel({ inbox }: { inbox: TwinInbox | null }) {
	const [status, setStatus] = useState<any>(null);
	const [models, setModels] = useState<TwinModelRow[]>([]);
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
	useInterval(async () => {
		try {
			setModels((await twin.settings()).models ?? []);
		} catch {
			/* the models card just stays empty */
		}
	}, 30000);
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

	if (!status) return <div className="mx-auto max-w-6xl p-4 text-sm text-base-400">{error || '读取中…'}</div>;
	const wechat = (status.channels ?? []).find((c: any) => c.name === 'wechat');
	const main = models.find((m) => m.role.startsWith('主循环'));
	const writer = models.find((m) => m.role.startsWith('写回复'));
	const providers = usage?.providers ?? [];
	const calls = providers.reduce((n: number, r: any) => n + (r.calls ?? 0), 0);
	const cost = providers.reduce((n: number, r: any) => n + (r.usd ?? 0), 0);

	return (
		<div className="mx-auto max-w-6xl space-y-4 p-4 text-sm">
			{error && <div className="text-red-500">{error}</div>}

			<div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
				<Tile
					label="发送"
					tone={status.preview_only ? '' : status.dry_run ? 'text-emerald-600 dark:text-emerald-400' : 'text-red-600 dark:text-red-400'}
					sub={status.preview_only ? '桌面通知模式' : status.dry_run ? '每条都要你批准（单独设成自动的除外）' : '直接发出，顶栏可切回预览'}
				>
					{status.preview_only ? '在微信里手动发' : status.dry_run ? '预览模式' : '自动发送'}
				</Tile>
				<Tile
					label="微信"
					tone={wechat?.ready ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600'}
					sub={wechat ? (wechat.error ? wechat.error : `上次轮询 ${ago(wechat.last_poll)}`) : '没有微信通道'}
				>
					{wechat ? (wechat.ready ? '已接入' : wechat.error ? '等待重连' : '启动中') : '—'}
				</Tile>
				<Tile label="主循环模型" sub={writer?.models?.[0] ? `写回复：${writer.models[0]}` : undefined}>
					<span className="font-mono text-sm">{main?.models?.[0] ?? `${status.llm.backend}`}</span>
				</Tile>
				<Tile label={`近 ${usageDays} 天模型调用`} sub={cost ? `估算 $${cost.toFixed(4)}（只算有公开价的）` : '估算只算有公开价的 API'}>
					{calls.toLocaleString()} 次
				</Tile>
			</div>

			<div className="grid gap-4 lg:grid-cols-2">
				<section className={card}>
					<h3 className="mb-3 font-medium">运行</h3>
					<Rows
						rows={[
							['本人称呼', status.owner_name],
							['接管时长', `${status.takeover_minutes} 分钟`],
							['新消息等你', status.confirm_seconds ? `${status.confirm_seconds} 秒，超时交给 agent` : '不等待'],
							['群聊模式', `${status.groups.mode}（阈值 ${status.groups.threshold}）`],
							['活跃会话', status.sessions],
							...(status.attention ? ([['等待查看', `${status.attention.queue.length} 个会话`]] as [string, ReactNode][]) : []),
							['已运行', uptime(status.uptime)],
							['地址', twinBase() || location.origin]
						]}
					/>
				</section>
				<section className={card}>
					<h3 className="mb-3 flex items-center gap-2 font-medium">
						谁在干什么
						<button className="ml-auto text-xs font-normal text-base-500 hover:underline" onClick={() => setTab('settings')}>
							去设置里换
						</button>
					</h3>
					{models.length ? (
						<dl className="grid grid-cols-[minmax(7rem,auto)_1fr] gap-x-3 gap-y-1.5 text-[13px]">
							{models.map((m) => (
								<div key={m.role} className="contents">
									<dt className="text-base-500">{m.role.split('：')[0]}</dt>
									<dd className="min-w-0 break-all font-mono text-[12px]">
										{m.models.length ? (
											m.models.map((x, i) => (
												<span key={x}>
													{i ? ' → ' : ''}
													<span className={i ? 'text-base-400' : ''}>{x}</span>
												</span>
											))
										) : (
											<span className="text-base-400">没有可用的</span>
										)}
										{m.note && <span className="ml-1 font-sans text-[11px] text-base-400">（{m.note}）</span>}
									</dd>
								</div>
							))}
						</dl>
					) : (
						<div className="text-xs text-base-400">读取中…</div>
					)}
				</section>
			</div>

			{(status.channels ?? []).length > 0 && (
				<div className={`grid gap-4 ${status.channels.length > 1 ? 'lg:grid-cols-2' : ''}`}>
					{(status.channels ?? []).map((ch: any) => (
						<section key={ch.name} className={card}>
							<h3 className="mb-3 flex items-center gap-2 font-medium">
								{ch.name}
								<span className={`size-2 rounded-full ${ch.ready ? 'bg-emerald-500' : 'bg-amber-500'}`}></span>
								<span className="text-xs font-normal text-base-500">{ch.ready ? '已接入' : ch.error ? '等待重连' : '启动中'}</span>
								{ch.name === 'wechat' && (
									<button className="ml-auto text-xs font-normal text-base-500 hover:underline" onClick={() => setTab('wechat')}>
										微信客户端 ›
									</button>
								)}
							</h3>
							<Rows
								rows={[
									...(ch.preview_only ? ([['收件来源', '桌面通知 · 仅预览']] as [string, ReactNode][]) : []),
									...(ch.focused !== undefined ? ([['微信在前台', ch.focused ? '是（agent 暂停，发送会被拒绝）' : '否']] as [string, ReactNode][]) : []),
									...(ch.last_poll !== undefined ? ([['上次轮询', ago(ch.last_poll)]] as [string, ReactNode][]) : []),
									...(ch.error ? ([['连接错误', <span className="text-red-500">{ch.error}</span>]] as [string, ReactNode][]) : []),
									...(ch.last_recovery ? ([['最近重连', ago(ch.last_recovery)]] as [string, ReactNode][]) : []),
									...(Object.keys(ch.unreadable ?? {}).length
										? ([['正在重读', Object.entries(ch.unreadable).map(([n, a]) => `${n}（${a} 次）`).join('、')]] as [string, ReactNode][])
										: []),
									...(ch.scope ? ([['范围', ch.scope === 'all' ? '所有聊天' : ch.scope === 'private' ? '所有私聊' : '只看名单']] as [string, ReactNode][]) : []),
									['配置的会话', (ch.configured ?? []).join('、') || '无（按范围）'],
									['正在看', ch.watching !== undefined ? `${ch.watching} 个聊天` : (ch.chats ?? []).map((c: { title: string }) => c.title).join('、') || '无']
								]}
							/>
						</section>
					))}
				</div>
			)}

			<section className={card}>
				<h3 className="mb-2 flex items-center gap-2 font-medium">
					Token 用量
					<span className="text-xs font-normal text-base-500">按实际答话的 API</span>
					<span className="ml-auto flex gap-1">
						{[1, 7, 30].map((d) => (
							<button
								key={d}
								className={`rounded-lg px-2 py-0.5 text-xs ${usageDays === d ? 'bg-base-100 dark:bg-base-850' : 'text-base-400 hover:text-base-700 dark:hover:text-base-200'}`}
								onClick={() => setUsageDays(d)}
							>
								{d} 天
							</button>
						))}
					</span>
				</h3>
				{usageError ? (
					<div className="text-xs text-red-500">{usageError}</div>
				) : providers.length ? (
					<>
						<div className="overflow-x-auto">
							<table className="w-full text-xs">
								<thead>
									<tr className="border-b border-base-100 text-base-400 dark:border-base-850">
										<th className="py-1.5 text-left font-normal">服务 / 模型</th>
										<th className="py-1.5 text-right font-normal">调用</th>
										<th className="py-1.5 text-right font-normal">输入</th>
										<th className="py-1.5 text-right font-normal">缓存命中</th>
										<th className="py-1.5 text-right font-normal">未命中</th>
										<th className="py-1.5 text-right font-normal">输出</th>
										<th className="py-1.5 text-right font-normal">命中率</th>
										<th className="py-1.5 text-right font-normal">估算</th>
									</tr>
								</thead>
								<tbody>
									{providers.map((row: any) => (
										<tr key={row.provider + '/' + row.model} className="border-b border-base-100 tabular-nums last:border-0 dark:border-base-850">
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
						<div className="mt-2 text-[11px] text-base-400">DeepSeek 自动前缀缓存，命中越高越省；估算按公开价，仅供参考。ChatGPT 订阅不计费，只记调用。</div>
					</>
				) : (
					<div className="text-xs text-base-400">这段时间还没有模型调用。</div>
				)}
			</section>

			{!!status.errors?.length && (
				<section className="rounded-2xl border border-red-200 p-4 dark:border-red-900">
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

			<section className={card}>
				<h3 className="mb-2 flex items-center gap-2 font-medium">
					最近的接管决定
					<button className="ml-auto text-xs font-normal text-base-500 hover:underline" onClick={() => refreshTwin()}>
						刷新
					</button>
				</h3>
				{inbox?.takeover?.history?.length ? (
					<table className="w-full text-xs">
						<tbody>
							{[...inbox.takeover.history].reverse().map((h) => (
								<tr key={h.id} className="border-b border-base-100 last:border-0 dark:border-base-850">
									<td className="w-24 py-1.5 text-base-400">{clock(h.ts)}</td>
									<td className="py-1.5">{h.title}</td>
									<td className="py-1.5">{h.action === 'scheduled' ? '排队查看' : ACTION_LABELS[h.action] ?? h.action}</td>
									<td className="py-1.5 text-base-500">{BY[h.by] ?? h.by}</td>
									<td className="py-1.5 text-right text-base-400">{h.messages} 条</td>
								</tr>
							))}
						</tbody>
					</table>
				) : (
					<div className="text-xs text-base-400">预览模式的私聊会先询问你，自动模式直接交给 agent。还没有记录。</div>
				)}
			</section>
		</div>
	);
}

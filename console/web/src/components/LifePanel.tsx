// The agent's own day: what it is doing, its timeline, what it browsed, whom it thought of messaging
// and why, and its attention queue.
import { useState } from 'react';
import { twin, clock } from '../lib/twin';
import TurnChain from './TurnChain';
import { errText, useInterval } from './ui';

const KIND: Record<string, string> = { choose: '安排', browse: '上网', initiative: '主动找人', research: '查资料' };
const STREAM: Record<string, string> = { heard: '听到', said: '说', did: '在做', thought: '想', owner: '你本人' };
const KIND_LABEL: Record<string, string> = { once: '一次', repeat: '反复', when: '条件' };
const STREAM_TONE: Record<string, string> = {
	heard: 'text-sky-600 dark:text-sky-400',
	said: 'text-emerald-600 dark:text-emerald-400',
	did: 'text-amber-600 dark:text-amber-400',
	thought: 'text-violet-600 dark:text-violet-400',
	owner: 'text-rose-600 dark:text-rose-400'
};
const ICON: Record<string, string> = { sleep: '😴', eat: '🍚', research: '💻', game: '🎮', browse: '🌐', phone: '📱', out: '🚶', rest: '😌' };
const card = 'rounded-2xl border border-base-100 p-4 dark:border-base-850';

export default function LifePanel() {
	const [chain, setChain] = useState<{ turn_id: string; title: string } | null>(null);
	const [data, setData] = useState<any>(null);
	const [stream, setStream] = useState<any>(null);
	const [error, setError] = useState('');

	useInterval(async () => {
		try {
			const [d, s] = await Promise.all([twin.life(), twin.stream().catch(() => null)]);
			setData(d);
			setStream(s);
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	}, 5000);

	return (
		<>
			{chain && <TurnChain turnId={chain.turn_id} title={chain.title} onClose={() => setChain(null)} />}
			<div className="mx-auto grid max-w-7xl items-start gap-4 p-4 text-sm lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
				{error && <div className="text-red-500 lg:col-span-2">{error}</div>}
				{data && (
					<>
						<div className="flex min-w-0 flex-col gap-4">						<section className={`${card}`}>
							{data.life?.now?.kind ? (
								<div className="flex items-center gap-3">
									<span className="text-3xl">{ICON[data.life.now.kind] ?? '•'}</span>
									<div>
										<div className="text-base font-medium">现在：{data.life.now.activity}</div>
										<div className="text-xs text-base-500">
											{data.life.now.note} · {data.life.now.since}–{data.life.now.until}
										</div>
									</div>
									<div className="ml-auto text-right text-xs text-base-500">
										{!!data.mind?.paused_for && <div>你在用微信，暂停 {data.mind.paused_for}s</div>}
										<div>{data.mind?.queue?.length ?? 0} 个会话等着看</div>
									</div>
								</div>
							) : (
								<div className="text-base-400">还没开始安排一天（启动后几秒内会选第一件事）</div>
							)}
							{!!data.interests?.length && (
								<div className="mt-3 flex flex-wrap gap-1">
									{data.interests.map((t: string) => (
										<span key={t} className="rounded-full bg-base-100 px-2 py-0.5 text-[11px] text-base-600 dark:bg-base-850 dark:text-base-300">
											{t}
										</span>
									))}
								</div>
							)}
						</section>
						<section className={card}>
							<h3 className="mb-2 font-medium">今天做了什么</h3>
							{(data.life?.history ?? []).length ? (
								[...data.life.history].reverse().map((h: any, i: number) => (
									<div key={i} className="flex gap-2 border-b border-base-100 py-1.5 text-xs last:border-0 dark:border-base-850">
										<span className="w-10 shrink-0 tabular-nums text-base-400">{clock(h.start)}</span>
										<span>{ICON[h.kind] ?? '•'}</span>
										<span className="shrink-0 font-medium">{h.label}</span>
										<span className="text-base-400">{h.minutes}分</span>
										<span className="truncate text-base-500" title={h.note}>
											{h.note}
										</span>
									</div>
								))
							) : (
								<div className="text-xs text-base-400">还没有</div>
							)}
						</section>
						<section className={card}>
							<h3 className="mb-2 font-medium">注意力（看消息的顺序）</h3>
							{(data.mind?.queue ?? []).map((q: any, i: number) => (
								<div key={i} className="flex gap-2 py-1 text-xs">
									<span className="font-medium">{q.title || q.chat}</span>
									<span className="truncate text-base-500">{q.summary}</span>
									<span className="ml-auto shrink-0 text-base-400">
										优先 {q.priority} · {q.in}s 后看
									</span>
								</div>
							))}
							{(data.mind?.recent ?? []).length
								? [...data.mind.recent]
										.reverse()
										.slice(0, 15)
										.map((r: any, i: number) => (
											<div key={i} className="flex gap-2 py-0.5 text-[11px] text-base-500">
												<span className="tabular-nums text-base-400">{clock(r.ts)}</span>
												<span>{r.event === 'read' ? '看了' : r.event === 'dropped' ? '放下' : r.event}</span>
												<span className="truncate">{r.chat}</span>
												<span className="ml-auto">{r.detail}</span>
											</div>
										))
								: !(data.mind?.queue ?? []).length && <div className="text-xs text-base-400">现在没有在等的</div>}
						</section>
						<section className={card}>
							<h3 className="mb-2 font-medium">想主动找谁</h3>
							{(data.initiative?.log ?? []).length ? (
								[...data.initiative.log].reverse().map((e: any, i: number) => (
									<div key={i} className="border-b border-base-100 py-1.5 text-xs last:border-0 dark:border-base-850">
										<div className="flex gap-2">
											<span className="tabular-nums text-base-400">{clock(e.ts)}</span>
											<span className="text-base-500">{e.reason}</span>
											<span className={`ml-auto ${e.outcome === '发了' ? 'font-medium text-violet-600 dark:text-violet-400' : 'text-base-400'}`}>
												{e.outcome}
												{e.to ? ` → ${e.to}` : ''}
											</span>
										</div>
										{e.why && <div className="text-base-500">理由：{e.why}</div>}
										{e.lines && <div className="text-base-700 dark:text-base-300">「{e.lines.join(' / ')}」</div>}
										{e.finding && <div className="truncate text-base-400">看到的：{e.finding}</div>}
									</div>
								))
							) : (
								<div className="text-xs text-base-400">还没想过（拿起手机或刷到好东西时会考虑，每天最多 {data.initiative?.per_day} 次）</div>
							)}
						</section>
						</div>
						<div className="flex min-w-0 flex-col gap-4">						{stream && (
							<section className={`${card}`}>
								<h3 className="mb-1 font-medium">思路流</h3>
								<div className="mb-2 text-[11px] text-base-400">
									全局思路窗口有 {stream.in_context} 条记录。当前群聊和私聊的近期原文在各自的会话记忆里查看。
								</div>
								{stream.summary && (
									<div className="mb-2 rounded-xl bg-base-50 p-2 text-xs text-base-600 dark:bg-base-900 dark:text-base-300">
										<span className="font-medium">更早的摘要：</span>
										{stream.summary}
									</div>
								)}
								{!!stream.open_threads?.length && (
									<div className="mb-2 text-xs">
										<span className="font-medium">我的打算：</span>
										{stream.open_threads.map((t: any, i: number) => (
											<div key={i} className="ml-2 text-base-600 dark:text-base-300">
												· <span className="text-base-400">[{KIND_LABEL[t.kind] ?? t.kind}]</span> {t.todo}{' '}
												<span className="text-base-400">
													（{t.chat} · 记于 {t.since}
													{t.kind === 'repeat' && ` · ${t.done_count ? `做过 ${t.done_count} 次` : '还没做过'}`}
													{t.due_ts && t.status !== 'stalled' && ` · ${clock(t.due_ts)} 到点`}
													{t.status === 'stalled' && ' · 叫了几次都没做'}）
												</span>
											</div>
										))}
									</div>
								)}
								<div className="max-h-[28rem] overflow-y-auto font-mono text-[11px] leading-5">
									{[...(stream.entries ?? [])].reverse().map((e: any) => (
										<div key={e.id} className="flex gap-2 border-b border-base-50 last:border-0 dark:border-base-900">
											<span className="shrink-0 text-base-400">{clock(e.ts)}</span>
											<span className={`w-10 shrink-0 ${STREAM_TONE[e.kind] ?? ''}`}>{STREAM[e.kind] ?? e.kind}</span>
											<span className="w-24 shrink-0 truncate text-base-500">{e.chat}</span>
											<span className="min-w-0 break-words">{e.text}</span>
										</div>
									))}
								</div>
							</section>
						)}
						<section className={`${card}`}>
							<h3 className="mb-1 font-medium">循环记录</h3>
							<div className="mb-2 text-[11px] text-base-400">
								agent 自己的每一步：安排做什么、上网的每一步、要不要主动找人。点开看完整的输入、思考和原始输出。
							</div>
							{(data.turns ?? []).length ? (
								data.turns.map((t: any) => (
									<button
										key={t.turn_id}
										className="flex w-full items-center gap-2 border-b border-base-100 py-1.5 text-left text-xs last:border-0 hover:bg-base-50 dark:border-base-850 dark:hover:bg-base-900"
										onClick={() => setChain({ turn_id: t.turn_id, title: `${KIND[t.kind] ?? t.kind} · ${clock(t.ts)}` })}
									>
										<span className="w-14 shrink-0 tabular-nums text-base-400">{clock(t.ts)}</span>
										<span className="w-14 shrink-0 rounded bg-base-100 px-1.5 text-center text-[11px] dark:bg-base-850">{KIND[t.kind] ?? t.kind}</span>
										<span className="shrink-0 text-base-500">{t.reason}</span>
										<span className="truncate">→ {t.summary}</span>
										<span className="ml-auto shrink-0 text-base-400">
											{t.steps} 次模型调用 · <span className="underline">决策链</span>
										</span>
									</button>
								))
							) : (
								<div className="text-xs text-base-400">还没有记录（重启后开始记录）</div>
							)}
						</section>
						<section className={card}>
							<h3 className="mb-2 font-medium">上网看到的</h3>
							{(data.findings ?? []).length ? (
								data.findings.map((f: any, i: number) => (
									<div key={i} className="border-b border-base-100 py-1.5 text-xs last:border-0 dark:border-base-850">
										<div className="flex gap-2">
											<span className="tabular-nums text-base-400">{clock(f.ts)}</span>
											<span className="font-medium">{f.topic}</span>
										</div>
										{f.quote && <div className="text-base-600 dark:text-base-300">{f.quote}</div>}
										{f.source && (
											<a className="break-all text-blue-600 underline dark:text-blue-400" href={f.source} target="_blank" rel="noreferrer">
												{f.source}
											</a>
										)}
									</div>
								))
							) : (
								<div className="text-xs text-base-400">还没有</div>
							)}
						</section>
						</div>
					</>
				)}
			</div>
		</>
	);
}

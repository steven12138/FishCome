// One chat: messages, the agent's turns (click for the full decision chain), group relevance,
// previews waiting for approval, relationship memory, and the owner's controls (take over, hand
// back, wake, reply as myself).
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';
import {
	twin,
	twinMedia,
	refreshTwin,
	clock,
	until,
	takeoverRemaining,
	ACTION_LABELS,
	OUTCOME_LABELS,
	type TwinChat,
	type TwinChatDetail,
	type TwinMessage,
	type TwinTurn
} from '../lib/twin';
import TurnChain from './TurnChain';
import { errText, useNow } from './ui';

type Item =
	| { kind: 'msg'; ts: number; m: TwinMessage; rel?: TwinChatDetail['relevance'][number] }
	| { kind: 'turn'; ts: number; t: TwinTurn };
type ChainTurn = TwinTurn & { live?: boolean };

const durations = [30, 60, 300, 900, 3600, 14400, 86400];
const durationLabel = (seconds: number) =>
	seconds === 86400
		? '1 天'
		: seconds >= 3600 && seconds % 3600 === 0
			? `${seconds / 3600} 小时`
			: seconds >= 60 && seconds % 60 === 0
				? `${seconds / 60} 分钟`
				: `${seconds} 秒`;
const audienceLabel: Record<string, string> = { agent: '在对 agent 说', group: '面向全群', others: '群友之间', unclear: '对象不明确' };
const MEDIA_LABEL: Record<string, string> = { image: '图片', sticker: '表情', video: '视频' };
const who = (m: TwinMessage) => (m.outgoing ? (m.by_agent ? 'agent' : '我') : m.sender_name || m.sender_id || '对方');
const body = (m: TwinMessage) => (m.kind === 'text' ? m.text : `[${m.kind}] ${m.text ?? ''}`);
const caption = (m: TwinMessage) => (m.text ? m.text : `[${MEDIA_LABEL[m.kind] ?? m.kind}]`);

export default function ChatPanel({ chat, dryRun, onBack }: { chat: TwinChat; dryRun: boolean; onBack: () => void }) {
	const key = useMemo(() => ({ channel: chat.channel, chat: chat.chat }), [chat.channel, chat.chat]);
	const isGroup = chat.chat.endsWith('@chatroom') || !!chat.last?.is_group;
	const mobile = window.innerWidth < 768;
	const [detail, setDetail] = useState<TwinChatDetail | null>(null);
	const [error, setError] = useState('');
	const [limit, setLimit] = useState(150);
	const [syncing, setSyncing] = useState(false);
	const [draft, setDraft] = useState('');
	const [sending, setSending] = useState(false);
	const [edits, setEdits] = useState<Record<string, string>>({});
	const [busy, setBusy] = useState<Record<string, boolean>>({});
	const [chainTurn, setChainTurn] = useState<ChainTurn | null>(null);
	const [showInfo, setShowInfo] = useState(false);
	const [broken, setBroken] = useState<Record<string, boolean>>({});
	const [zoomed, setZoomed] = useState('');
	const now = useNow(250);
	const scroller = useRef<HTMLDivElement>(null);
	const lastCount = useRef(0);
	const limitRef = useRef(limit);
	limitRef.current = limit;
	// After a load: stick to the bottom, or keep the reader's place when older lines were prepended.
	const pendingScroll = useRef<{ bottom?: boolean; keepFrom?: number } | null>(null);

	const load = useCallback(async () => {
		try {
			const next = await twin.chat(key, limitRef.current);
			const el = scroller.current;
			const nearBottom = !el || el.scrollHeight - el.scrollTop - el.clientHeight < 120;
			const count = next.messages.length + next.turns.length + next.previews.length;
			if (count !== lastCount.current && (nearBottom || lastCount.current === 0) && !pendingScroll.current)
				pendingScroll.current = { bottom: true };
			lastCount.current = count;
			setDetail(next);
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	}, [key]);

	useLayoutEffect(() => {
		const el = scroller.current;
		const want = pendingScroll.current;
		if (!el || !want) return;
		pendingScroll.current = null;
		if (want.keepFrom !== undefined) el.scrollTop += el.scrollHeight - want.keepFrom;
		else if (want.bottom) el.scrollTo({ top: el.scrollHeight });
	}, [detail]);

	useEffect(() => {
		let stopped = false;
		let timer: ReturnType<typeof setTimeout>;
		const poll = async () => {
			await load();
			if (!stopped) timer = setTimeout(poll, 2000);
		};
		poll();
		return () => {
			stopped = true;
			clearTimeout(timer);
		};
	}, [load]);

	const relByMsg = useMemo(() => new Map((detail?.relevance ?? []).map((r) => [r.msg_id, r])), [detail]);
	const contextByTurn = useMemo(() => new Map((detail?.group_contexts ?? []).map((c) => [c.turn_id, c])), [detail]);
	const items: Item[] = useMemo(
		() =>
			detail
				? ([
						...detail.messages.map((m) => ({ kind: 'msg' as const, ts: m.ts, m, rel: relByMsg.get(m.msg_id) })),
						...detail.turns.map((t) => ({ kind: 'turn' as const, ts: t.ts, t }))
					] as Item[]).sort((a, b) => a.ts - b.ts)
				: [],
		[detail, relByMsg]
	);
	const takeoverSeconds = detail?.takeover_seconds ?? chat.takeover_seconds ?? 30;
	const takeoverUntil = detail ? detail.takeover_until : chat.takeover_until;
	const remaining = takeoverRemaining(takeoverUntil, now);
	const hasMore = !!detail && detail.messages.length >= limit;

	// Older messages: first what the store already has, keeping the reader's place.
	const showEarlier = async () => {
		pendingScroll.current = { keepFrom: scroller.current?.scrollHeight ?? 0 };
		limitRef.current += 300;
		setLimit(limitRef.current);
		lastCount.current = -1;
		await load();
	};
	const onScroll = () => {
		const el = scroller.current;
		if (el && el.scrollTop < 40 && hasMore && !syncing) void showEarlier();
	};

	// What WeChat has loaded but the store has not: scroll up in WeChat first.
	const syncHistory = async () => {
		setSyncing(true);
		try {
			const r = await twin.syncHistory(key);
			const since = r.oldest ? new Date(r.oldest * 1000).toLocaleString() : '';
			toast.success(
				r.added
					? `补进 ${r.added} 条（微信里已加载 ${r.loaded} 条，最早到 ${since}）`
					: `没有新的旧消息（微信里已加载 ${r.loaded} 条${since ? '，最早到 ' + since : ''}）。在微信里把这个聊天再往上翻，再点一次`
			);
			if (r.added) {
				limitRef.current = Math.max(limitRef.current, (detail?.messages.length ?? 0) + r.added + 50);
				setLimit(limitRef.current);
				pendingScroll.current = { keepFrom: scroller.current?.scrollHeight ?? 0 };
				lastCount.current = -1;
				await load();
			}
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setSyncing(false);
		}
	};

	const act = async (id: string, fn: () => Promise<unknown>, ok?: string) => {
		setBusy((b) => ({ ...b, [id]: true }));
		try {
			await fn();
			if (ok) toast.success(ok);
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy((b) => ({ ...b, [id]: false }));
			await Promise.all([load(), refreshTwin()]);
		}
	};

	const reply = async () => {
		const text = draft.trim();
		if (!text || sending) return;
		setSending(true);
		try {
			await twin.reply(key, text);
			setDraft('');
		} catch (e) {
			toast.error(`没发出去：${errText(e)}`);
		} finally {
			setSending(false);
			await Promise.all([load(), refreshTwin()]);
		}
	};

	const turnStub = (turn_id: string, action: string, extra: Partial<ChainTurn> = {}): ChainTurn => ({
		turn_id,
		action,
		outcome: '',
		ts: 0,
		focus: '',
		strength: null,
		tone: '',
		cue: '',
		...extra
	});

	return (
		<>
			{chainTurn && (
				<TurnChain
					live={!!chainTurn.live}
					turnId={chainTurn.turn_id}
					title={`${chat.title} · ${ACTION_LABELS[chainTurn.action] ?? chainTurn.action}`}
					onClose={() => setChainTurn(null)}
				/>
			)}

			<div className="flex min-h-0 flex-1">
				<div className="flex min-w-0 flex-1 flex-col">
					{/* header */}
					<div className="flex flex-wrap items-center gap-2 border-b border-base-100 px-4 py-2 dark:border-base-850">
						{mobile && (
							<button className="rounded-lg px-1.5 py-1 text-sm hover:bg-base-100 dark:hover:bg-base-850" onClick={onBack}>
								‹
							</button>
						)}
						<div className="min-w-0">
							<div className="truncate text-sm font-medium">{chat.title}</div>
							<div className="truncate text-xs text-base-400">
								{chat.chat.startsWith('unmatched:') ? '未匹配联系人 · 仅此条通知' : chat.channel + ' · ' + chat.chat}
								{chat.busy && (
									<>
										{' · '}
										{chat.active_turn ? (
											<button
												className="text-violet-600 underline dark:text-violet-400"
												onClick={() => setChainTurn(turnStub(chat.active_turn!, 'thinking', { live: true }))}
											>
												agent 思考中 · 看它在干嘛
											</button>
										) : (
											<span className="text-violet-600 dark:text-violet-400">agent 思考中</span>
										)}
									</>
								)}
							</div>
						</div>
						<div className="ml-auto flex flex-wrap items-center gap-1.5 text-xs">
							<div className="flex items-stretch overflow-hidden rounded-lg border border-base-200 dark:border-base-800">
								{remaining ? (
									<>
										<button
											className="bg-base-900 px-2.5 py-1.5 text-white disabled:opacity-50 dark:bg-base-100 dark:text-base-900"
											disabled={busy.resume}
											onClick={() => act('resume', () => twin.resume(key), '已交还 agent')}
										>
											交还 agent
										</button>
										<span className="min-w-14 px-2 py-1.5 text-center tabular-nums" aria-label={`接管剩余 ${remaining}`}>
											{remaining}
										</span>
									</>
								) : (
									<>
										<button
											className="px-2.5 py-1.5 hover:bg-base-100 disabled:opacity-50 dark:hover:bg-base-850"
											disabled={busy.takeover || busy.takeoverClock || !takeoverSeconds}
											onClick={() => act('takeover', () => twin.takeover(key), '已接管')}
										>
											我来接管
										</button>
										<select
											className="border-l border-base-200 bg-transparent px-1 text-xs outline-none dark:border-base-800"
											value={takeoverSeconds}
											disabled={busy.takeoverClock}
											onChange={(e) => act('takeoverClock', () => twin.takeoverClock(key, Number(e.currentTarget.value)))}
											aria-label="接管时长"
											title="本人回复和手动接管使用同一个时长"
										>
											{!durations.includes(takeoverSeconds) && <option value={takeoverSeconds}>{durationLabel(takeoverSeconds)}</option>}
											{durations.map((s) => (
												<option key={s} value={s}>
													{durationLabel(s)}
												</option>
											))}
										</select>
									</>
								)}
							</div>
							{isGroup &&
								(chat.engaged_until && chat.engaged_until > Date.now() / 1000 ? (
									<button
										className="rounded-lg bg-violet-600 px-2.5 py-1.5 text-white hover:bg-violet-700 disabled:opacity-50"
										disabled={busy.engage}
										title="停止让 agent 参与这个群的讨论"
										onClick={() => act('engage', () => twin.engage(key, 0), '已停止参与讨论')}
									>
										参与讨论中 · {until(chat.engaged_until)}
									</button>
								) : (
									<button
										className="rounded-lg border border-violet-300 px-2.5 py-1.5 text-violet-700 hover:bg-violet-50 disabled:opacity-50 dark:border-violet-800 dark:text-violet-300 dark:hover:bg-violet-950"
										disabled={busy.engage}
										title="接下来 30 分钟，群里每条消息都交给 agent 判断要不要接话，并马上看一眼"
										onClick={() => act('engage', () => twin.engage(key, 30), 'agent 参与讨论 30 分钟')}
									>
										参与讨论
									</button>
								))}
							<select
								className={`rounded-lg border px-2 py-1.5 text-xs disabled:opacity-50 ${
									chat.preview === false
										? 'border-emerald-400 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950 dark:text-emerald-300'
										: 'border-base-200 bg-transparent dark:border-base-800'
								}`}
								disabled={busy.mode}
								title="这个对话怎么发：交给 agent 自动发、每条都要你审批、或者跟随全局开关"
								value={chat.send_mode ?? 'default'}
								onChange={(e) => {
									const mode = e.currentTarget.value as 'auto' | 'preview' | 'default';
									act(
										'mode',
										() => twin.setSendMode(key, mode),
										mode === 'auto' ? '这个对话交给 agent 自动发' : mode === 'preview' ? '这个对话每条都要你审批' : '这个对话跟随全局开关'
									);
								}}
							>
								<option value="default">跟随全局（现在{chat.send_mode ? '' : chat.preview ? '要审批' : '自动发'}）</option>
								<option value="auto">agent 接管 · 自动发</option>
								<option value="preview">每条都要我审批</option>
							</select>
							<button
								className="rounded-lg border border-base-200 px-2.5 py-1.5 hover:bg-base-100 disabled:opacity-50 dark:border-base-800 dark:hover:bg-base-850"
								disabled={busy.wake}
								title="让 agent 现在看一眼最后一条消息（群里没 @ 也会处理）"
								onClick={() => act('wake', () => twin.wake(key), 'agent 正在看')}
							>
								叫醒 agent
							</button>
							<button
								className="rounded-lg border border-rose-200 px-2.5 py-1.5 text-rose-700 hover:bg-rose-50 disabled:opacity-50 dark:border-rose-900 dark:text-rose-300 dark:hover:bg-rose-950"
								disabled={busy.block}
								title="永久拉黑：agent 不再回这个对话，也不再看它的消息（已有记录移出它能看到的范围）。可以在「设置 › 黑名单」里恢复"
								onClick={async () => {
									if (!confirm(`拉黑「${chat.title || chat.chat}」？agent 以后不聊也不看这个对话，可以在「设置 › 黑名单」恢复。`)) return;
									setBusy((b) => ({ ...b, block: true }));
									try {
										await twin.setBlocked(key, true, chat.title);
										toast.success('已拉黑');
										await refreshTwin();
										onBack();
									} catch (e) {
										toast.error(errText(e));
										setBusy((b) => ({ ...b, block: false }));
									}
								}}
							>
								拉黑
							</button>
							<button
								className={`rounded-lg px-2.5 py-1.5 hover:bg-base-100 dark:hover:bg-base-850 ${showInfo ? 'bg-base-100 dark:bg-base-850' : ''}`}
								onClick={() => setShowInfo(!showInfo)}
							>
								{isGroup ? '记忆与群聊判断' : '会话记忆'}
							</button>
						</div>
					</div>

					{/* timeline */}
					<div ref={scroller} onScroll={onScroll} className="min-h-0 flex-1 space-y-1.5 overflow-y-auto px-4 py-3">
						{detail && chat.channel === 'wechat' && (
							<div className="flex flex-wrap items-center justify-center gap-2 pb-2 text-xs text-base-500">
								{hasMore && (
									<button
										className="rounded-lg border border-base-200 px-2 py-1 hover:bg-base-50 dark:border-base-800 dark:hover:bg-base-850"
										onClick={showEarlier}
									>
										显示更早
									</button>
								)}
								<button
									className="rounded-lg border border-base-200 px-2 py-1 hover:bg-base-50 disabled:opacity-50 dark:border-base-800 dark:hover:bg-base-850"
									disabled={syncing}
									title="先在微信里把这个聊天往上翻，翻到哪里，就能把到那里为止的消息存进来"
									onClick={syncHistory}
								>
									{syncing ? '同步中…' : '从微信同步更早的消息'}
								</button>
							</div>
						)}
						{error && <div className="text-xs text-red-500">{error}</div>}
						{detail && !items.length && <div className="py-10 text-center text-sm text-base-400">还没有消息</div>}
						{items.map((item, i) => {
							if (item.kind === 'msg') {
								const m = item.m;
								const media = twinMedia(m.media);
								return (
									<div key={`m:${m.msg_id}:${m.ts}`} className={`flex ${m.outgoing ? 'justify-end' : 'justify-start'}`}>
										<div className="max-w-[75%]">
											<div className={`mb-0.5 flex gap-1.5 text-[11px] text-base-400 ${m.outgoing ? 'justify-end' : ''}`}>
												<span className={m.by_agent ? 'text-violet-600 dark:text-violet-400' : ''}>{who(m)}</span>
												<span>{clock(m.ts)}</span>
												{m.mentions_me && <span className="text-amber-600">@我</span>}
												{m.reply_to_me && <span className="text-amber-600">回复我</span>}
											</div>
											<div
												className={`whitespace-pre-wrap break-words rounded-2xl px-3 py-1.5 text-sm ${
													m.outgoing
														? m.by_agent
															? 'bg-violet-50 text-violet-950 dark:bg-violet-950/60 dark:text-violet-100'
															: 'bg-emerald-50 text-emerald-950 dark:bg-emerald-950/60 dark:text-emerald-100'
														: 'bg-base-100 dark:bg-base-850'
												}`}
											>
												{m.quote && (
													<div className="mb-1 border-l-2 border-base-300 pl-2 text-xs text-base-500 dark:border-base-600">{m.quote}</div>
												)}
												{media && !broken[m.media ?? ''] ? (
													<>
														<a
															href={media}
															target="_blank"
															rel="noreferrer"
															onClick={(e) => {
																e.preventDefault();
																setZoomed(media);
															}}
														>
															<img
																src={media}
																alt={caption(m)}
																loading="lazy"
																className={`my-0.5 block max-h-64 max-w-full rounded-lg ${m.kind === 'sticker' ? 'max-h-32' : ''}`}
																onError={() => setBroken((b) => ({ ...b, [m.media ?? '']: true }))}
															/>
														</a>
														{m.text && <div className="mt-1 max-w-64 text-xs opacity-60">{m.text}</div>}
													</>
												) : (
													body(m)
												)}
											</div>
											{item.rel && (
												<div
													className={`mt-0.5 text-[11px] ${item.rel.wake ? 'text-amber-600 dark:text-amber-400' : 'text-base-400'}`}
													title={JSON.stringify(item.rel.features)}
												>
													相关性 {item.rel.score.toFixed(1)} · {item.rel.wake ? '叫醒 agent' : '不理'} · {item.rel.mode}
													{!!item.rel.reasons.length && ` · ${item.rel.reasons.join('，')}`}
												</div>
											)}
										</div>
									</div>
								);
							}
							const t = item.t;
							const context = contextByTurn.get(t.turn_id);
							return (
								<div key={`t:${t.turn_id}:${t.ts}:${i}`} className="flex justify-center">
									<button
										className="max-w-[85%] truncate rounded-full border border-dashed border-base-200 px-3 py-0.5 text-[11px] text-base-500 hover:border-base-400 hover:text-base-800 dark:border-base-800 dark:hover:text-base-200"
										disabled={!t.turn_id}
										title={t.turn_id ? '查看完整决策链' : '没有决策记录'}
										onClick={() => setChainTurn(t)}
									>
										{context && `群聊 · ${context.message_count} 条${context.topic ? ` · ${context.topic}` : ''} · `}
										{ACTION_LABELS[t.action] ?? t.action} → {OUTCOME_LABELS[t.outcome] ?? t.outcome}
										{t.strength ? ` · 意愿 ${t.strength}/5` : ''}
										{t.tone ? ` · ${t.tone}` : ''}
										{t.cue && !context ? ` · ${t.cue}` : ''}
										{t.turn_id && <span className="ml-1 underline">决策链</span>}
									</button>
								</div>
							);
						})}

						{/* previews waiting for approval */}
						{(detail?.previews ?? []).map((p) => {
							const value = edits[p.msg_id] ?? p.text;
							const edited = edits[p.msg_id] !== undefined && edits[p.msg_id] !== p.text;
							return (
								<div key={p.msg_id} className="flex justify-end">
									<div className="w-full max-w-[75%] rounded-2xl border border-blue-200 bg-blue-50/60 p-2.5 dark:border-blue-900 dark:bg-blue-950/40">
										<div className="mb-1 flex items-center gap-2 text-[11px] text-blue-700 dark:text-blue-300">
											<span>agent 想这样回 · {clock(p.ts)}</span>
											<span className="ml-auto">{chat.preview_only ? '预览' : '待审批'}</span>
										</div>
										<textarea
											className="w-full resize-none rounded-lg bg-white/80 px-2 py-1.5 text-sm outline-none dark:bg-base-900/60"
											rows={Math.min(5, Math.max(1, Math.ceil(value.length / 28)))}
											value={value}
											onChange={(e) => setEdits((x) => ({ ...x, [p.msg_id]: e.currentTarget.value }))}
										></textarea>
										<div className="mt-1.5 flex justify-end gap-1.5 text-xs">
											<button
												className="rounded-lg px-2.5 py-1 text-base-500 hover:bg-white disabled:opacity-50 dark:hover:bg-base-850"
												disabled={busy[p.msg_id]}
												onClick={() => act(p.msg_id, () => twin.discardPreview(key, p.msg_id), '已丢弃')}
											>
												丢弃
											</button>
											{chat.preview_only ? (
												<button
													className="rounded-lg bg-blue-600 px-2.5 py-1 text-white"
													onClick={() => act(p.msg_id, () => navigator.clipboard.writeText(value), '已复制')}
												>
													复制草稿
												</button>
											) : (
												<button
													className="rounded-lg bg-blue-600 px-2.5 py-1 font-medium text-white hover:bg-blue-700 disabled:opacity-50"
													disabled={busy[p.msg_id]}
													onClick={() =>
														act(p.msg_id, () => twin.sendPreview(key, p.msg_id, edited ? edits[p.msg_id] : undefined), `已发到 ${chat.title}`)
													}
												>
													{edited ? '改完发送' : '发送'}
												</button>
											)}
										</div>
									</div>
								</div>
							);
						})}
					</div>

					{/* owner composer */}
					{chat.preview_only ? (
						<div className="border-t border-base-100 px-4 py-2.5 text-xs text-base-500">微信桌面通知模式。可复制草稿，在微信里回复。</div>
					) : (
						<div className="border-t border-base-100 px-4 py-2.5 dark:border-base-850">
							<div className="flex items-end gap-2">
								<textarea
									className="max-h-40 min-h-[2.25rem] flex-1 resize-none rounded-xl bg-base-50 px-3 py-2 text-sm outline-none dark:bg-base-850"
									rows={1}
									placeholder={`以我本人身份发到「${chat.title}」（Enter 发送，Shift+Enter 换行）`}
									value={draft}
									onChange={(e) => setDraft(e.currentTarget.value)}
									onKeyDown={(e) => {
										if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
											e.preventDefault();
											reply();
										}
									}}
								></textarea>
								<button
									className="rounded-xl bg-emerald-600 px-3 py-2 text-sm font-medium text-white hover:bg-emerald-700 disabled:opacity-40"
									disabled={!draft.trim() || sending}
									onClick={reply}
								>
									{sending ? '发送中' : '发送'}
								</button>
							</div>
							<div className="mt-1 text-[11px] text-base-400">
								这里发出的是你本人的消息，会真实发到{isGroup ? '群' : '对方'}「{chat.title}」。
								{chat.channel === 'wechat' ? '本人发言后按会话的接管时钟暂停。' : '发送后会自动接管这个会话。'}
								{dryRun ? 'agent 目前只生成预览。' : ''}
							</div>
						</div>
					)}
				</div>

				{showInfo && (
					<aside className="w-80 shrink-0 overflow-y-auto border-l border-base-100 px-4 py-3 text-sm dark:border-base-850">
						{detail?.short_term && (
							<>
								<h3 className="mb-1 font-medium">会话短期记忆</h3>
								{detail.short_term.summary && (
									<div className="mb-2 whitespace-pre-wrap text-xs leading-5 text-base-600 dark:text-base-300">{detail.short_term.summary}</div>
								)}
								<details className="rounded-lg border border-base-100 px-2 py-1.5 text-xs dark:border-base-850">
									<summary className="cursor-pointer">近期原文 · {detail.short_term.recent.length} 条</summary>
									<div className="mt-1 max-h-72 overflow-y-auto">
										{[...detail.short_term.recent].reverse().map((entry) => (
											<div key={entry.msg_id} className="border-b border-base-100 py-1.5 last:border-0 dark:border-base-850">
												<div className="flex gap-2 text-base-500">
													<span>{entry.by_agent ? 'agent' : entry.outgoing ? '你本人' : entry.sender_name}</span>
													<span className="ml-auto">{clock(entry.ts)}</span>
												</div>
												{entry.quote && <div className="truncate text-base-400">{entry.quote}</div>}
												<div className="whitespace-pre-wrap break-words">{entry.text || `[${entry.kind}]`}</div>
											</div>
										))}
									</div>
								</details>
							</>
						)}
						<div className="mb-1 mt-5 flex items-center">
							<span className="font-medium">关系记忆</span>
							<button
								className="ml-auto rounded-lg px-2 py-0.5 text-xs text-base-500 hover:bg-base-100 disabled:opacity-50 dark:hover:bg-base-850"
								disabled={busy.remember}
								onClick={() => act('remember', () => twin.remember(key), '关系记忆已刷新')}
							>
								{busy.remember ? '整理中…' : '重新整理'}
							</button>
						</div>
						{detail?.impression?.text ? (
							<>
								<div className="whitespace-pre-wrap text-xs leading-5 text-base-700 dark:text-base-300">{detail.impression.text}</div>
								<div className="mt-1 text-[11px] text-base-400">
									基于 {detail.impression.samples} 条记录 · {clock(detail.impression.ts)}
								</div>
							</>
						) : (
							<div className="text-xs text-base-400">还没有。聊天记录够多后会自动整理，也可以点「重新整理」。</div>
						)}

						{isGroup && detail?.group_policy === 'conversation' ? (
							<>
								<div className="mb-1 mt-5 font-medium">群聊判断</div>
								{(detail.group_contexts ?? []).length ? (
									(detail.group_contexts ?? []).map((context) => (
										<button
											key={context.turn_id}
											className="block w-full border-b border-base-100 py-2 text-left text-xs dark:border-base-850"
											onClick={() => setChainTurn(turnStub(context.turn_id, context.action, { ts: context.ts }))}
										>
											<div className="flex gap-2">
												<span>{context.topic || '当前讨论'}</span>
												<span className="ml-auto text-base-400">{clock(context.ts)}</span>
											</div>
											<div className="text-base-500">
												{context.message_count} 条 · {audienceLabel[context.audience]} · {ACTION_LABELS[context.action] ?? context.action}
											</div>
											{context.reason && <div className="pt-1">{context.reason}</div>}
										</button>
									))
								) : (
									<div className="text-xs text-base-400">等下一段群聊结束后显示。</div>
								)}
							</>
						) : isGroup ? (
							<>
								<div className="mb-1 mt-5 font-medium">群消息相关性</div>
								{(detail?.relevance ?? []).length ? (
									[...(detail?.relevance ?? [])].reverse().map((r) => (
										<div key={r.msg_id} className="border-b border-base-100 py-1.5 text-xs dark:border-base-850">
											<div className="flex gap-2">
												<span className={`tabular-nums ${r.wake ? 'text-amber-600' : 'text-base-500'}`}>{r.score.toFixed(1)}</span>
												<span>{r.wake ? '叫醒' : '不理'}</span>
												<span className="text-base-400">{r.mode}</span>
												<span className="ml-auto text-base-400">{clock(r.ts)}</span>
											</div>
											{!!r.reasons.length && <div className="text-base-500">{r.reasons.join('，')}</div>}
										</div>
									))
								) : (
									<div className="text-xs text-base-400">还没有记录</div>
								)}
							</>
						) : null}
					</aside>
				)}
				{zoomed && (
					<button
						type="button"
						className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 p-4"
						aria-label="关闭图片"
						onClick={() => setZoomed('')}
					>
						<img src={zoomed} alt="" className="max-h-full max-w-full rounded-lg" />
					</button>
				)}
			</div>
		</>
	);
}

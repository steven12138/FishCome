// Which chats the agent may start a topic in by itself (initiative), and what each chat likes to talk
// about. Replies are not affected.
import { useState } from 'react';
import { toast } from 'sonner';
import { twin, type TwinInitiative, type TwinInitiativeChat } from '../lib/twin';
import { errText, useInterval } from './ui';

const MODES: { id: TwinInitiative['mode']; label: string; help: string }[] = [
	{ id: 'auto', label: '它自己挑', help: '私聊里聊过的人，加上它最近 3 天说过话、已经安静下来的群' },
	{ id: 'list', label: '只在勾选的聊天', help: '只在下面打开开关的聊天里主动找人、开话题' },
	{ id: 'off', label: '不主动', help: '不主动找任何人' }
];
const splitTopics = (text: string) =>
	text
		.split(/[\n,，、;；]/)
		.map((x) => x.trim())
		.filter(Boolean);
const ago = (ts: number | null | undefined) => {
	if (!ts) return '';
	const s = Math.round(Date.now() / 1000 - ts);
	if (s < 3600) return `${Math.max(1, Math.round(s / 60))} 分钟前`;
	if (s < 86400) return `${Math.round(s / 3600)} 小时前`;
	return `${Math.round(s / 86400)} 天前`;
};
const focusSelect = (node: HTMLInputElement | null) => {
	if (node && document.activeElement !== node) {
		node.focus();
		node.select();
	}
};

export default function InitiativePanel() {
	const [data, setData] = useState<TwinInitiative | null>(null);
	const [error, setError] = useState('');
	const [busy, setBusy] = useState<Record<string, boolean>>({});
	const [filter, setFilter] = useState('');
	const [show, setShow] = useState<'all' | 'allowed' | 'blocked' | 'private' | 'group'>('all');
	const [summarizing, setSummarizing] = useState<Record<string, boolean>>({});
	const [summarizingAll, setSummarizingAll] = useState(false);
	const [editTopic, setEditTopic] = useState<{ chat: string; index: number; text: string } | null>(null);
	const [adding, setAdding] = useState<Record<string, string>>({});
	const [open, setOpen] = useState<Record<string, boolean>>({});

	const load = async () => {
		try {
			setData(await twin.initiative());
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	};
	useInterval(load, 20000);

	const commit = async (c: TwinInitiativeChat, topics: string[]) => {
		const clean = [...new Set(topics.map((x) => x.trim()).filter(Boolean))];
		try {
			setData(await twin.setInitiative({ chat: c.chat, interests: clean }));
		} catch (e) {
			toast.error(errText(e));
		}
	};
	const removeTopic = (c: TwinInitiativeChat, index: number) => commit(c, c.interests.filter((_, i) => i !== index));
	const saveEdit = async (c: TwinInitiativeChat) => {
		if (!editTopic || editTopic.chat !== c.chat) return;
		const { index, text } = editTopic;
		setEditTopic(null);
		if (text.trim() === c.interests[index]) return;
		const next = [...c.interests];
		next.splice(index, 1, ...splitTopics(text));
		await commit(c, next);
	};
	const saveAdd = async (c: TwinInitiativeChat) => {
		const text = adding[c.chat] ?? '';
		setAdding((a) => ({ ...a, [c.chat]: '' }));
		if (splitTopics(text).length) await commit(c, [...c.interests, ...splitTopics(text)]);
	};
	const summarize = async (c: TwinInitiativeChat) => {
		setSummarizing((s) => ({ ...s, [c.chat]: true }));
		try {
			const r = await twin.summarizeInterests({ chat: c.chat });
			toast.success(`「${c.title}」爱聊：${(r.interests ?? []).join('、')}`);
			setEditTopic(null);
			await load();
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setSummarizing((s) => ({ ...s, [c.chat]: false }));
		}
	};
	const summarizeAll = async () => {
		setSummarizingAll(true);
		try {
			const r = await twin.summarizeInterests({ all: true });
			toast.success(`开始总结 ${r.started ?? 0} 个聊天（你手改过的不动），一个一个来，过一会儿会陆续出现`);
			setTimeout(load, 15000);
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setSummarizingAll(false);
		}
	};
	const setMode = async (mode: TwinInitiative['mode']) => {
		if (!data || data.mode === mode) return;
		try {
			setData(await twin.setInitiative({ mode }));
			toast.success(
				mode === 'list' ? '改成只在勾选的聊天主动了（名单为空时先按它自己会挑的勾上）' : mode === 'off' ? '不再主动找人了' : '改回它自己挑了'
			);
		} catch (e) {
			toast.error(errText(e));
		}
	};
	const toggle = async (c: TwinInitiativeChat) => {
		setBusy((b) => ({ ...b, [c.chat]: true }));
		try {
			setData(await twin.setInitiative({ chat: c.chat, allowed: !c.listed }));
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy((b) => ({ ...b, [c.chat]: false }));
		}
	};

	if (!data) return <div className="mx-auto max-w-5xl p-4 text-sm text-base-400">{error || '读取中…'}</div>;
	const rows = data.chats.filter((c) => {
		if (filter && !`${c.title} ${c.chat}`.toLowerCase().includes(filter.toLowerCase())) return false;
		if (show === 'allowed') return c.allowed;
		if (show === 'blocked') return !c.allowed;
		if (show === 'private') return !c.group;
		if (show === 'group') return c.group;
		return true;
	});
	const allowedCount = data.chats.filter((c) => c.allowed).length;

	return (
		<div className="mx-auto max-w-5xl p-4 text-sm">
			<section className="rounded-2xl border border-base-100 p-4 dark:border-base-850">
				<h3 className="mb-1 font-medium">主动开话题</h3>
				<div className="mb-3 text-xs text-base-500">
					决定它能在哪些聊天里自己先开口（分享刷到的东西、接上次的话、找熟人聊两句）。别人找它照常回，不受这里影响。 今天主动找过 {data.sent_today}{' '}
					次，每天最多 {data.per_day} 次，同一个聊天一天最多一次。 每个聊天的「爱聊」用来把刷到的新闻对上该发的地方：可以自己改，也可以自动总结；空闲时它也会自己补上、过几天刷新一次，你改过的不会被覆盖。
				</div>
				<div className="flex flex-wrap gap-2">
					{MODES.map((m) => (
						<button
							key={m.id}
							className={`rounded-xl border px-3 py-2 text-left transition ${
								data.mode === m.id
									? 'border-base-900 bg-base-900 text-white dark:border-base-100 dark:bg-base-100 dark:text-base-900'
									: 'border-base-200 hover:bg-base-50 dark:border-base-800 dark:hover:bg-base-850'
							}`}
							onClick={() => setMode(m.id)}
						>
							<div className="font-medium">{m.label}</div>
							<div className="text-[11px] opacity-70">{m.help}</div>
						</button>
					))}
				</div>
				{!!data.listed_unknown.length && (
					<div className="mt-2 text-xs text-amber-600 dark:text-amber-400">
						名单里有对不上聊天的：{data.listed_unknown.join('、')}（可以去 设置 › 主动与兴趣 里删掉）
					</div>
				)}
			</section>

			<section className="mt-3 rounded-2xl border border-base-100 p-4 dark:border-base-850">
				<div className="mb-2 flex flex-wrap items-center gap-2">
					<h3 className="font-medium">聊天</h3>
					<span className="text-xs text-base-400">
						允许 {allowedCount} / {data.chats.length}
					</span>
					<select
						className="ml-auto rounded-lg border border-base-200 bg-transparent px-2 py-1 text-xs outline-none dark:border-base-800"
						value={show}
						onChange={(e) => setShow(e.currentTarget.value as typeof show)}
					>
						<option value="all">全部</option>
						<option value="allowed">只看允许的</option>
						<option value="blocked">只看不允许的</option>
						<option value="private">私聊</option>
						<option value="group">群</option>
					</select>
					<input
						className="w-44 rounded-lg border border-base-200 bg-transparent px-2 py-1 text-xs outline-none dark:border-base-800"
						placeholder="搜名字或 id"
						value={filter}
						onChange={(e) => setFilter(e.currentTarget.value)}
					/>
					<button
						className="rounded-lg border border-base-200 px-2 py-1 text-xs disabled:opacity-40 dark:border-base-800"
						disabled={summarizingAll}
						title="按每个聊天最近的消息总结大家爱聊什么；你手改过的不动"
						onClick={summarizeAll}
					>
						全部自动总结爱聊什么
					</button>
				</div>
				{data.mode === 'auto' ? (
					<div className="mb-2 text-xs text-base-500">现在是「它自己挑」：右边是它按规则会不会考虑。想逐个开关，切到上面的「只在勾选的聊天」。</div>
				) : data.mode === 'off' ? (
					<div className="mb-2 text-xs text-base-500">现在是「不主动」：所有聊天都不会主动开口。开关改的是名单，切到「只在勾选的聊天」后生效。</div>
				) : null}
				<ul className="-mx-3">
					{rows.length ? (
						rows.map((c) => {
							const on = data.mode === 'auto' ? c.allowed : c.listed;
							return (
								<li key={c.chat} className="py-1">
									<div
										role="button"
										tabIndex={0}
										className={`flex cursor-pointer items-center gap-3 rounded-xl px-3 py-3 transition hover:bg-base-50 dark:hover:bg-base-850/60 ${
											open[c.chat] ? 'bg-base-50 dark:bg-base-850/60' : ''
										}`}
										onClick={() => setOpen((o) => ({ ...o, [c.chat]: !o[c.chat] }))}
										onKeyDown={(e) => (e.key === 'Enter' || e.key === ' ') && setOpen((o) => ({ ...o, [c.chat]: !o[c.chat] }))}
									>
										<span
											className={`shrink-0 rounded-lg px-2 py-1 text-xs ${
												c.group ? 'bg-sky-100 text-sky-700 dark:bg-sky-900/40 dark:text-sky-300' : 'bg-base-100 text-base-600 dark:bg-base-800 dark:text-base-300'
											}`}
										>
											{c.group ? '群' : '私聊'}
										</span>
										<div className="min-w-0 flex-1">
											<div className="truncate text-[15px]">
												{c.title}
												{c.owner && <span className="ml-1.5 text-xs text-amber-600">主人</span>}
											</div>
											<div className="mt-0.5 truncate text-xs text-base-400">
												最后消息 {ago(c.last)}
												{!!c.agent_lines && ` · 它说过 ${c.agent_lines} 句`}
												{data.mode === 'auto' && ` · ${c.auto_why}`}
												{c.muted && ' · 你接管中'}
											</div>
											<div className="mt-1 truncate text-[13px] text-base-500 dark:text-base-400">
												爱聊：{c.interests.length ? c.interests.join(' · ') : '还没有，点开设置'}
											</div>
										</div>
										{data.mode === 'auto' ? (
											<span
												className={`shrink-0 rounded-full px-3 py-1 text-sm ${
													c.allowed ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300' : 'bg-base-100 text-base-500 dark:bg-base-800'
												}`}
											>
												{c.allowed ? '会考虑' : '不考虑'}
											</span>
										) : (
											<>
												<span className={`w-12 shrink-0 text-right text-sm ${c.allowed ? 'text-emerald-600 dark:text-emerald-400' : 'text-base-400'}`}>
													{c.allowed ? '允许' : '不允许'}
												</span>
												<button
													role="switch"
													aria-checked={c.listed}
													aria-label={`允许在「${c.title}」主动开话题`}
													className={`relative h-7 w-12 shrink-0 rounded-full transition disabled:opacity-50 ${on ? 'bg-emerald-500' : 'bg-base-300 dark:bg-base-700'}`}
													disabled={busy[c.chat]}
													onClick={(e) => {
														e.stopPropagation();
														toggle(c);
													}}
													onKeyDown={(e) => e.stopPropagation()}
												>
													<span className={`absolute top-0.5 h-6 w-6 rounded-full bg-white shadow transition-all ${on ? 'left-[22px]' : 'left-0.5'}`}></span>
												</button>
											</>
										)}
										<span className={`shrink-0 text-base-400 transition ${open[c.chat] ? 'rotate-90' : ''}`} aria-hidden="true">
											›
										</span>
									</div>

									{open[c.chat] && (
										<div className="mx-3 mb-2 mt-1 rounded-xl border border-base-100 p-4 dark:border-base-800">
											<div className="mb-3 flex items-baseline gap-2">
												<span className="text-sm font-medium">这里的人爱聊什么</span>
												{!!c.interests.length && (
													<span className="text-xs text-base-400">
														{c.interests_by === 'owner' ? '你改过' : '自动总结的'}
														{c.interests_updated ? ` · ${ago(c.interests_updated)}` : ''}
													</span>
												)}
												<span className="ml-auto truncate text-xs text-base-400">{c.chat}</span>
											</div>
											<div className="flex flex-wrap gap-2">
												{c.interests.length ? (
													c.interests.map((topic, i) =>
														editTopic && editTopic.chat === c.chat && editTopic.index === i ? (
															<input
																key={topic + i}
																ref={focusSelect}
																className="h-9 w-56 rounded-lg border border-sky-400 bg-transparent px-3 text-sm outline-none"
																value={editTopic.text}
																onChange={(e) => setEditTopic({ ...editTopic, text: e.currentTarget.value })}
																onKeyDown={(e) => {
																	if (e.key === 'Enter') saveEdit(c);
																	if (e.key === 'Escape') setEditTopic(null);
																}}
																onBlur={() => saveEdit(c)}
															/>
														) : (
															<span
																key={topic + i}
																className="inline-flex h-9 items-center overflow-hidden rounded-lg border border-base-200 bg-white text-sm dark:border-base-700 dark:bg-base-900"
															>
																<button
																	className="h-full px-3 hover:bg-base-50 dark:hover:bg-base-800"
																	title="点一下改"
																	onClick={() => setEditTopic({ chat: c.chat, index: i, text: topic })}
																>
																	{topic}
																</button>
																<button
																	className="flex h-full w-9 items-center justify-center border-l border-base-200 text-lg leading-none text-base-400 hover:bg-red-50 hover:text-red-600 dark:border-base-700 dark:hover:bg-red-900/30"
																	title="删掉"
																	aria-label={`删掉 ${topic}`}
																	onClick={() => removeTopic(c, i)}
																>
																	×
																</button>
															</span>
														)
													)
												) : (
													<span className="py-2 text-sm text-base-400">还没有。可以在下面加，或者让它自动总结。</span>
												)}
											</div>
											<div className="mt-4 flex flex-col gap-2 sm:flex-row">
												<input
													className="h-10 min-w-0 flex-1 rounded-lg border border-base-200 bg-transparent px-3 text-sm outline-none focus:border-sky-400 dark:border-base-700"
													placeholder="加话题，回车加上；一次写几个用顿号分开"
													value={adding[c.chat] ?? ''}
													onChange={(e) => {
														const value = e.currentTarget.value;
														setAdding((a) => ({ ...a, [c.chat]: value }));
													}}
													onKeyDown={(e) => e.key === 'Enter' && !e.nativeEvent.isComposing && saveAdd(c)}
												/>
												<button
													className="h-10 rounded-lg bg-base-900 px-5 text-sm text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
													disabled={!(adding[c.chat] ?? '').trim()}
													onClick={() => saveAdd(c)}
												>
													添加
												</button>
												<button
													className="h-10 rounded-lg border border-base-200 px-4 text-sm hover:bg-base-50 disabled:opacity-40 dark:border-base-700 dark:hover:bg-base-800"
													disabled={summarizing[c.chat]}
													onClick={() => summarize(c)}
												>
													{summarizing[c.chat] ? '总结中…' : '↻ 重新自动总结'}
												</button>
											</div>
											<div className="mt-2 text-xs text-base-400">
												点话题直接改，× 删掉。自动总结会读最近 150 条消息、替换现在这几条；你改过的，空闲时它不会自己覆盖。
											</div>
										</div>
									)}
								</li>
							);
						})
					) : (
						<li className="py-4 text-center text-xs text-base-400">没有符合的聊天</li>
					)}
				</ul>
			</section>

			{!!data.log.length && (
				<section className="mt-3 rounded-2xl border border-base-100 p-4 dark:border-base-850">
					<h3 className="mb-2 font-medium">最近的念头</h3>
					<ul className="space-y-1 text-xs">
						{[...data.log]
							.reverse()
							.slice(0, 12)
							.map((item, i) => (
								<li key={i} className="flex gap-2">
									<span className="shrink-0 text-base-400">{ago(item.ts)}</span>
									<span className="truncate">{item.reason}</span>
									<span className="ml-auto shrink-0 text-base-500">
										{item.outcome}
										{item.to ? ` → ${item.to}` : ''}
									</span>
								</li>
							))}
					</ul>
				</section>
			)}
		</div>
	);
}

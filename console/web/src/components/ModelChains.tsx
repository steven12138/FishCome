// 「谁来干什么」: each role (main loop, writer, background) is an ordered list of models, the first
// one doing the work and the rest tried in turn when the one before errors. Edits go into the
// settings page's draft (focus_backend + focus_fallback, …) and are saved with its save button;
// the chips show how each model is doing in the running chain (settings.chain_state).
import { useState } from 'react';
import { twin, type TwinChainState, type TwinField } from '../lib/twin';
import { Tooltip, errText } from './ui';

const ROLES = [
	{ role: 'focus', primary: 'focus_backend', backups: 'focus_fallback', title: '主循环', desc: '思考、调工具、读网页、整理记忆' },
	{ role: 'writer', primary: 'writer_backend', backups: 'writer_fallback', title: '写回复', desc: '说出口的话' },
	{ role: 'backend', primary: 'backend', backups: 'fallback', title: '后台', desc: '日常活动、主动找人、空闲探索、看图' },
	{ role: 'draw', primary: 'draw_model', backups: 'draw_fallback', title: '画图', desc: '偶尔画图玩梗，只能用 ChatGPT 订阅' }
] as const;
const EFFORTS = [
	{ value: 'low', label: '低' },
	{ value: 'medium', label: '中' },
	{ value: 'high', label: '高' }
];
// Fields this component draws itself; the settings page leaves them out of the plain form.
export const CHAIN_KEYS = new Set<string>([...ROLES.flatMap((r) => [r.primary, r.backups]), 'focus_effort']);

type Ping = { busy?: boolean; answered?: boolean; ms?: number; reply?: string; error?: string };
const lines = (v: unknown) =>
	(Array.isArray(v) ? v : String(v ?? '').split('\n')).map((x) => String(x).trim()).filter(Boolean);
// A CLI without a model runs as "claude_cli:default" in the chain.
const runtimeName = (v: string) => (v.includes(':') ? v : `${v}:default`);
const ago = (s: number) => (s < 60 ? '刚刚' : s < 3600 ? `${Math.round(s / 60)} 分钟前` : `${Math.round(s / 3600)} 小时前`);
const chip = 'shrink-0 rounded-full px-2 py-0.5 text-[11px]';

export default function ModelChains({
	fields,
	draft,
	setValue,
	chains,
	drawOn
}: {
	fields: TwinField[];
	draft: Record<string, any>;
	setValue: (name: string, value: any) => void;
	chains?: Record<string, TwinChainState[]>;
	drawOn: boolean;
}) {
	const [pings, setPings] = useState<Record<string, Ping>>({});
	const [drag, setDrag] = useState<{ role: string; from: number; over: number } | null>(null);
	const field = (key: string) => fields.find((f) => f.key === key);

	const ping = async (value: string) => {
		setPings((p) => ({ ...p, [value]: { busy: true } }));
		try {
			const r = await twin.pingModel(value);
			setPings((p) => ({ ...p, [value]: r }));
		} catch (e) {
			setPings((p) => ({ ...p, [value]: { answered: false, error: errText(e) } }));
		}
	};

	return (
		<div className="flex flex-col gap-4">
			{ROLES.map(({ role, primary, backups, title, desc }) => {
				const pf = field(primary);
				const bf = field(backups);
				if (!pf || !bf) return null;
				const pk = `llm.${primary}`;
				const bk = `llm.${backups}`;
				const options = bf.options ?? [];
				const labels = bf.option_labels ?? {};
				const ready = bf.option_ready ?? {};
				const label = (v: string) => labels[v] ?? v;

				const head = String(draft[pk] ?? '');
				const sameAsMain = role === 'writer' && !head;
				const list = sameAsMain ? [] : [head, ...lines(draft[bk]).filter((v) => v !== head)];
				const saved = role === 'writer' && !pf.value ? [] : [String(pf.value ?? ''), ...lines(bf.value).filter((v) => v !== pf.value)];
				const dirty = JSON.stringify(list) !== JSON.stringify(saved);
				const setList = (next: string[]) => {
					setValue(pk, next[0] ?? '');
					setValue(bk, next.slice(1).join('\n'));
				};
				const move = (from: number, to: number) => {
					if (to < 0 || to >= list.length || from === to) return;
					const next = [...list];
					next.splice(to, 0, next.splice(from, 1)[0]);
					setList(next);
				};
				const running = chains?.[role] ?? [];
				const addable = options.filter((o) => o && !list.includes(o));

				const status = (v: string) => {
					if (ready[v] === false) return <span className={`${chip} bg-red-50 text-red-600 dark:bg-red-950 dark:text-red-400`}>用不了</span>;
					const st = running.find((s) => s.name === runtimeName(v));
					if (!st)
						return (
							<span className={`${chip} bg-base-100 text-base-500 dark:bg-base-850`}>{dirty ? '保存后生效' : '没在跑'}</span>
						);
					if (st.cooling > 0)
						return (
							<Tooltip content={st.error} className="flex shrink-0">
								<span className={`${chip} bg-amber-50 text-amber-700 dark:bg-amber-950 dark:text-amber-300`}>
									歇着，{Math.ceil(st.cooling / 60)} 分钟后再试
								</span>
							</Tooltip>
						);
					if (st.error)
						return (
							<Tooltip content={st.error} className="flex shrink-0">
								<span className={`${chip} bg-rose-50 text-rose-600 dark:bg-rose-950 dark:text-rose-400`}>{ago(st.error_ago ?? 0)}出错</span>
							</Tooltip>
						);
					if (st.last)
						return (
							<span className={`${chip} bg-emerald-50 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-400`}>
								{st.ok_ago == null ? '在用' : `在用 · ${ago(st.ok_ago)}`}
							</span>
						);
					if (st.ok_ago != null) return <span className={`${chip} bg-base-100 text-base-500 dark:bg-base-850`}>{ago(st.ok_ago)}用过</span>;
					return <span className={`${chip} bg-base-100 text-base-400 dark:bg-base-850`}>{role === 'draw' ? '还没画过' : '还没轮到'}</span>;
				};

				return (
					<div key={role} className="rounded-xl border border-base-200 dark:border-base-800">
						<div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 pt-3">
							<span className="font-medium">{title}</span>
							<span className="text-xs text-base-400">{desc}</span>
							{dirty && <span className="h-2 w-2 rounded-full bg-amber-500" title="有没保存的改动"></span>}
							{role === 'focus' && field('focus_effort') && (
								<div className="ml-auto flex items-center gap-2 text-xs text-base-500">
									<Tooltip content="主循环里 GPT 模型想多久再动手；主力和备用都按这个。DeepSeek 等不看这项。" className="flex">
										<span>GPT 思考强度</span>
									</Tooltip>
									<div className="flex rounded-lg border border-base-200 p-0.5 dark:border-base-700">
										{EFFORTS.map((e) => (
											<button
												key={e.value}
												className={`h-6 rounded-md px-2.5 transition ${
													draft['llm.focus_effort'] === e.value
														? 'bg-base-900 text-white dark:bg-base-100 dark:text-base-900'
														: 'hover:bg-base-100 dark:hover:bg-base-800'
												}`}
												onClick={() => setValue('llm.focus_effort', e.value)}
											>
												{e.label}
											</button>
										))}
									</div>
									{draft['llm.focus_effort'] !== field('focus_effort')?.value && (
										<span className="h-2 w-2 rounded-full bg-amber-500" title="有没保存的改动"></span>
									)}
								</div>
							)}
							{role === 'draw' && !drawOn && (
								<span className="ml-auto text-xs text-amber-600 dark:text-amber-400">画图现在关着：在「能力与工具」里打开「偶尔画图玩梗」</span>
							)}
							{role === 'writer' && (
								<label className="ml-auto flex cursor-pointer items-center gap-2 text-xs text-base-500">
									<input
										type="checkbox"
										className="size-4"
										checked={sameAsMain}
										onChange={(e) => {
											if (e.currentTarget.checked) setValue(pk, '');
											else setValue(pk, String(draft['llm.focus_backend'] ?? '') || options.find((o) => o && ready[o]) || '');
										}}
									/>
									和主循环用同一套
								</label>
							)}
						</div>

						{sameAsMain ? (
							<div className="px-4 pt-2 pb-4 text-xs text-base-400">说出口的话由主循环那一套模型来写，备用也跟着主循环。</div>
						) : (
							<div className="p-2">
								{list.map((v, i) => {
									const p = pings[v];
									const over = drag?.role === role && drag.over === i && drag.from !== i;
									return (
										<div
											key={v}
											draggable
											onDragStart={() => setDrag({ role, from: i, over: i })}
											onDragOver={(e) => {
												if (drag?.role !== role) return;
												e.preventDefault();
												if (drag.over !== i) setDrag({ ...drag, over: i });
											}}
											onDrop={() => {
												if (drag?.role === role) move(drag.from, i);
												setDrag(null);
											}}
											onDragEnd={() => setDrag(null)}
											className={`group flex flex-wrap items-center gap-2 rounded-lg px-2 py-2 transition ${
												over ? 'bg-sky-50 ring-1 ring-sky-300 dark:bg-sky-950/40 dark:ring-sky-800' : 'hover:bg-base-50 dark:hover:bg-base-850'
											} ${drag?.role === role && drag.from === i ? 'opacity-40' : ''}`}
										>
											<span className="cursor-grab select-none text-base-300 active:cursor-grabbing dark:text-base-600" title="拖动调整顺序">
												⋮⋮
											</span>
											<span
												className={`w-12 shrink-0 text-center text-[11px] ${
													i ? 'text-base-400' : 'rounded bg-base-900 py-0.5 text-white dark:bg-base-100 dark:text-base-900'
												}`}
											>
												{i ? `备用 ${i}` : '主力'}
											</span>
											<span className={`min-w-0 flex-1 truncate ${ready[v] === false ? 'text-base-400 line-through' : ''}`} title={v}>
												{label(v)}
											</span>
											{status(v)}
											{p && !p.busy && (
												<Tooltip content={p.answered ? `回了「${p.reply}」` : p.error} className="flex shrink-0">
													<span className={`text-[11px] ${p.answered ? 'text-emerald-600 dark:text-emerald-400' : 'text-red-500'}`}>
														{p.answered ? `✓ ${((p.ms ?? 0) / 1000).toFixed(1)}s` : '✗ 没回'}
													</span>
												</Tooltip>
											)}
											<div className="flex shrink-0 items-center gap-1">
												{role !== 'draw' && (
													<button
														className="h-7 rounded-md border border-base-200 px-2 text-xs hover:border-sky-400 disabled:opacity-40 dark:border-base-700"
														disabled={p?.busy}
														onClick={() => ping(v)}
														title="发一句真实的请求，看它回不回、多快"
													>
														{p?.busy ? '测试中…' : '测一下'}
													</button>
												)}
												<button
													className="size-7 rounded-md text-base-400 hover:bg-base-100 disabled:opacity-30 dark:hover:bg-base-800"
													disabled={i === 0}
													onClick={() => move(i, i - 1)}
													title={i === 1 ? '换成主力' : '往前挪'}
												>
													↑
												</button>
												<button
													className="size-7 rounded-md text-base-400 hover:bg-base-100 disabled:opacity-30 dark:hover:bg-base-800"
													disabled={i === list.length - 1}
													onClick={() => move(i, i + 1)}
													title="往后挪"
												>
													↓
												</button>
												<button
													className="size-7 rounded-md text-base-400 hover:bg-red-50 hover:text-red-600 disabled:opacity-30 dark:hover:bg-red-950"
													disabled={list.length === 1 && role !== 'writer'}
													onClick={() => setList(list.filter((_, j) => j !== i))}
													title={list.length === 1 ? '去掉后和主循环用同一套' : '去掉'}
												>
													×
												</button>
											</div>
										</div>
									);
								})}
								<div className="flex flex-wrap items-center gap-2 px-2 pt-2 pb-1">
									<select
										className="h-8 max-w-full rounded-lg border border-dashed border-base-300 bg-transparent px-2 text-xs text-base-500 outline-none hover:border-sky-400 focus:border-sky-400 dark:border-base-700"
										value=""
										onChange={(e) => e.currentTarget.value && setList([...list, e.currentTarget.value])}
									>
										<option value="">+ 加一个备用…</option>
										{addable.map((o) => (
											<option key={o} value={o} disabled={ready[o] === false}>
												{label(o)}
											</option>
										))}
									</select>
									{bf.implicit && !dirty && (
										<span className="text-[11px] text-base-400">
											{role === 'focus'
												? '备用没单独设过，现在是自动的：有 DeepSeek 密钥就拿它兜底。改了就按你排的来。'
												: role === 'writer'
													? '备用没单独设过，现在跟着主循环那一套。改了就按你排的来。'
													: ''}
										</span>
									)}
									{role === 'draw' && (
										<span className="text-[11px] text-base-400">
											{pf.implicit && !dirty ? '没单独设过，现在用主循环的 GPT 模型。' : ''}
											订阅模型都画不出来时，最后用 codex CLI 再试一次。
										</span>
									)}
								</div>
							</div>
						)}
					</div>
				);
			})}
			<div className="text-[11px] leading-relaxed text-base-400">
				从上往下试：前一个出错（额度用完、余额不足、密钥失效、超时）就换下一个。额度和密钥类的错误会让它歇 10 分钟，这期间直接用后面的。拖动或用 ↑↓ 排顺序，排第一的就是主力。改完点下面保存，下一次调用就换，不用重启。
			</div>
		</div>
	);
}

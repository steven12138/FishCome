// The agent's main event loop, live: every stimulus and step (left) and the one context it thinks
// with, module by module (right).
import { useRef, useState } from 'react';
import { twin, clock } from '../lib/twin';
import { errText, useInterval } from './ui';

type Ev = { seq: number; ts: number; type: string; source: string; payload: any };

const LABEL: Record<string, string> = {
	'focus.notice': '注意到', 'focus.open': '打开聊天', 'focus.planner': '思考请求', 'focus.thought': '想法',
	'focus.tool': '工具', 'focus.stale': '发送前复查', 'focus.reply': '发出', 'focus.image': '发图',
	'focus.wait': '等待', 'focus.wait_end': '等待结束', 'focus.joined': '新消息并入', 'focus.fold': '记忆折叠',
	'focus.interrupted': '被打断改写', 'focus.restored': '重启后放回', 'focus.leisure': '空闲想看看',
	'focus.intention_due': '打算到点', 'focus.cat_mode': '猫娘模式', 'focus.feel': '心情/好感', 'focus.listen': '群里旁听',
	'focus.error': '出错', 'focus.model': '模型', message: '消息', send: '发送', send_stale: '复查拦下', send_blocked: '拒绝发送', tool: '工具'
};
const TONE: Record<string, string> = {
	'focus.notice': 'text-sky-600 dark:text-sky-400',
	'focus.open': 'text-indigo-600 dark:text-indigo-400',
	'focus.thought': 'text-violet-600 dark:text-violet-400',
	'focus.tool': 'text-amber-600 dark:text-amber-400',
	'focus.stale': 'text-orange-600 dark:text-orange-400',
	'focus.reply': 'text-emerald-600 dark:text-emerald-400',
	'focus.image': 'text-emerald-600 dark:text-emerald-400',
	'focus.wait': 'text-base-500',
	'focus.error': 'text-red-600 dark:text-red-400',
	'focus.model': 'text-teal-600 dark:text-teal-400'
};
// Who a model call was: the role it played (its chain in the console's model settings).
const ROLE: Record<string, string> = { focus: '主循环', writer: '写回复', agent: '后台', gem: '微调' };
const num = (n: any) => (typeof n === 'number' ? (n >= 10000 ? `${(n / 1000).toFixed(1)}k` : String(n)) : '—');
const ROLE_TONE: Record<string, string> = {
	focus: 'text-teal-600 dark:text-teal-400', writer: 'text-pink-600 dark:text-pink-400',
	agent: 'text-slate-500 dark:text-slate-400', gem: 'text-fuchsia-600 dark:text-fuchsia-400'
};
// "codex_http:gpt-6-luna" → "gpt-6-luna"; "gem-e4b-twin-v2-Q8_0.gguf" → "gem v2 Q8_0"
const shortModel = (m: string) => {
	const s = String(m || '?');
	const gem = s.match(/twin-(v\d+)-([^.]+)\.gguf$/);
	return gem ? `gem ${gem[1]} ${gem[2]}` : s.includes(':') ? s.split(':').slice(1).join(':') : s;
};
const label = (e: Ev) =>
	e.type === 'focus.model' ? `${ROLE[e.payload?.role] ?? e.payload?.role ?? '模型'}·${shortModel(e.payload?.model)}` : LABEL[e.type] ?? e.type;
const tone = (e: Ev) => (e.type === 'focus.model' ? ROLE_TONE[e.payload?.role] ?? TONE['focus.model'] : TONE[e.type] ?? 'text-base-600 dark:text-base-300');
const firstLine = (t: string) => (t || '').replace(/\s+/g, ' ').trim().slice(0, 90);
const MODULES: [string, string][] = [
	['identity', '设定（固定）'], ['people', '人物'], ['recalled', '想起来的事'], ['facts', '查到/知道的'],
	['summary', '较早的事（摘要）'], ['episodes', '之前发生了什么'], ['screen', '屏幕（打开的聊天）'],
	['scratch', '这一轮在想/做的'], ['tail', '此刻的状态']
];

const summary = (e: Ev): string => {
	const p = e.payload ?? {};
	switch (e.type) {
		case 'focus.notice':
			return `「${p.title}」${p.who}: ${p.text}  ·  ${p.debounce}（${p.due_in > 0 ? `${p.due_in}s 后看` : '马上看'}）`;
		case 'focus.open':
			return `「${p.title}」${p.messages} 条新消息${p.switched ? '（切换过来）' : ''}${p.waiting?.length ? ` · 还在等：${p.waiting.join('、')}` : ''}`;
		case 'focus.planner':
			return `第 ${p.round + 1} 轮 · 上下文 ${p.chars} 字`;
		case 'focus.thought':
			return `${p.content || '（没说想法）'}${p.calls?.length ? ` → ${p.calls.join(', ')}` : ' → 结束'}`;
		case 'focus.tool':
			return `${p.tool}(${Object.entries(p.args ?? {}).map(([k, v]) => `${k}=${String(v).slice(0, 60)}`).join(', ')}) → ${p.result}`;
		case 'focus.stale':
			return `新消息：${(p.newer ?? []).join(' / ')} · 草稿没发：${(p.draft ?? []).join(' / ')}`;
		case 'focus.reply':
			return `${p.preview ? '[预览] ' : ''}${(p.lines ?? []).join(' / ')}`;
		case 'focus.wait':
			return p.seconds ? `${p.seconds} 秒后再看` : '结束本轮';
		case 'focus.wait_end':
			return p.reason;
		case 'focus.fold':
			return p.ok ? '较早的经历折叠成摘要' : '折叠失败（模型没给出能用的摘要）';
		case 'focus.interrupted':
			return `写的时候又来了：${(p.newer ?? []).join(' / ')} · 原草稿：${(p.draft ?? []).join(' / ')} → 一起改写后再发`;
		case 'focus.restored':
			return `重启后把 ${p.messages} 条没人看过的消息放回队列`;
		case 'focus.leisure':
			return `现在有空（${p.activity}），想上网看看`;
		case 'focus.intention_due':
			return `#${p.id} ${p.text}`;
		case 'focus.cat_mode':
			return `${p.on ? '开' : '关'}${p.why ? ' · ' + p.why : ''}`;
		case 'focus.feel':
			return `${p.mood ? `心情 ${p.mood > 0 ? '+' : ''}${p.mood} ` : ''}${p.warmth ? `好感 ${p.warmth > 0 ? '+' : ''}${p.warmth} ` : ''}${p.why ? '· ' + p.why : ''}`;
		case 'focus.listen':
			return `想接一句但话不是冲我来的（${p.why_me || '没说和我有啥关系'}），没发`;
		case 'focus.error':
			return p.error;
		case 'focus.model': {
			const u = p.usage ?? {};
			const tokens = u.prompt_tokens != null ? ` · 入 ${num(u.prompt_tokens)}${u.cached_tokens ? `（缓存 ${num(u.cached_tokens)}）` : ''} 出 ${num(u.completion_tokens)}` : ` · ${num(p.input_chars)} 字`;
			const head = `${p.purpose || '（没说做什么）'} · ${p.seconds}s${tokens}${p.images ? ` · 图 ${p.images}` : ''}`;
			if (p.error) return `${head} → 出错：${p.error}`;
			const out = p.role === 'gem'
				? (p.skip ? '[不回]' : (p.lines ?? []).join(' / ') || '（没用上）') + (p.check ? ` · 检查：${p.check}` : '') + (p.tries > 1 ? ` · 写了 ${p.tries} 次` : '')
				: p.tool_calls?.length ? `${firstLine(p.output) ? firstLine(p.output) + ' ' : ''}→ ${p.tool_calls.map((c: any) => c.name).join(', ')}` : firstLine(p.output);
			return `${head} → ${out}`;
		}
		default:
			return JSON.stringify(p).slice(0, 200);
	}
};
const pretty = (v: any) => (typeof v === 'string' ? v : JSON.stringify(v, null, 2));

function Block({ title, text }: { title: string; text?: string }) {
	if (!text) return null;
	return (
		<div className="mb-1.5">
			<div className="text-[11px] font-semibold text-base-500">{title}</div>
			<pre className="max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-base-50 p-2 dark:bg-base-850">{text}</pre>
		</div>
	);
}

// One model call opened up: what came back raw (and its reasoning), then what it was given.
function ModelDetail({ p }: { p: any }) {
	return (
		<div className="mb-2 ml-4 border-l-2 border-teal-500/40 pl-2">
			{p.error && <Block title="出错" text={p.error} />}
			{!!p.fallback_errors?.length && <Block title="前面的模型没答上（换了下一个）" text={p.fallback_errors.join('\n')} />}
			<Block title="原样输出" text={p.output} />
			{!!p.tool_calls?.length && <Block title="调用的工具" text={p.tool_calls.map((c: any) => `${c.name}(${c.args})`).join('\n\n')} />}
			<Block title="推理过程（reasoning）" text={p.reasoning} />
			{p.check && <Block title="检查" text={p.check} />}
			{!!p.rejected?.length && <Block title="没用上的稿子" text={p.rejected.map((r: any) => `${r.raw}\n  ↳ ${r.check || '—'}`).join('\n\n')} />}
			<Block title={p.role === 'focus' ? '给它的最后一条（完整上下文见右边）' : '给它的输入'} text={p.input} />
			<Block title="system" text={p.system} />
		</div>
	);
}

export default function LoopPanel() {
	const [events, setEvents] = useState<Ev[]>([]);
	const seq = useRef(0);
	const [state, setState] = useState<any>(null);
	const [error, setError] = useState('');
	const [paused, setPaused] = useState(false);
	const [filter, setFilter] = useState('');
	const [modelsOnly, setModelsOnly] = useState(false);
	const [open, setOpen] = useState<Record<string, boolean>>({ screen: true, scratch: true, tail: false, identity: false });
	const [expanded, setExpanded] = useState<Record<number, boolean>>({});

	useInterval(
		async () => {
			if (paused) return;
			try {
				const [tl, st] = await Promise.all([twin.timeline(seq.current), twin.focusState()]);
				if (tl.events.length) {
					setEvents((old) => [...old, ...tl.events].slice(-600));
					seq.current = tl.seq;
				}
				setState(st);
				setError('');
			} catch (e) {
				setError(errText(e));
			}
		},
		1000,
		[paused]
	);

	const shown = events
		.filter((e) => !modelsOnly || e.type === 'focus.model')
		.filter((e) => !filter || e.type.includes(filter) || JSON.stringify(e.payload).includes(filter))
		.slice()
		.reverse();

	const count = (k: string) =>
		k === 'episodes'
			? `${state.modules.episodes.length} 条`
			: k === 'facts'
				? `${state.modules.facts.length} 条`
				: k === 'recalled'
					? `${state.modules.recalled.length} 条`
					: k === 'scratch'
						? `${state.modules.scratch.length} 步 · ${state.sizes.scratch} 字`
						: k === 'screen'
							? `${state.sizes.screen} 字`
							: '';

	return (
		<div className="grid h-full min-h-0 gap-3 p-3 text-sm lg:grid-cols-2">
			<section className="flex min-h-0 flex-col rounded-2xl border border-base-100 dark:border-base-850">
				<div className="flex items-center gap-2 border-b border-base-100 px-3 py-2 dark:border-base-850">
					<div className="font-medium">主循环</div>
					{state?.enabled ? (
						<div className="text-xs text-base-500">
							{state.busy ? '思考中' : '空闲'} · 在看「{state.focus_title}」 · 心情 {state.mood_words}
							{state.wait_until && ` · 等到 ${clock(state.wait_until)}`}
							{state.attending && ` · 正盯着「${state.attending}」到 ${clock(state.attending_until)}`}
							{!!state.loaded_tools?.length && ` · 手上的工具：${state.loaded_tools.join(', ')}`}
						</div>
					) : state ? (
						<div className="text-xs text-amber-600">主循环没开（[agent] loop = "focus"）</div>
					) : null}
					<div className="flex-1" />
					<button
						className={`rounded-lg px-2 py-1 text-xs ${modelsOnly ? 'bg-teal-600 text-white' : 'hover:bg-base-50 dark:hover:bg-base-850'}`}
						onClick={() => setModelsOnly(!modelsOnly)}
						title="只看模型调用：哪个模型、在做什么、用了多久、原样输出"
					>
						只看模型
					</button>
					<input
						value={filter}
						onChange={(e) => setFilter(e.currentTarget.value)}
						placeholder="筛选"
						className="w-28 rounded-lg bg-base-50 px-2 py-1 text-xs outline-none dark:bg-base-850"
					/>
					<button className="rounded-lg px-2 py-1 text-xs hover:bg-base-50 dark:hover:bg-base-850" onClick={() => setPaused(!paused)}>
						{paused ? '继续' : '暂停'}
					</button>
				</div>
				{!!state?.pending?.length && (
					<div className="border-b border-base-100 px-3 py-1.5 text-xs text-base-500 dark:border-base-850">
						手机上等着看：
						{state.pending.map((p: any) => `「${p.title}」${p.count}条${p.due_in != null ? `(${p.due_in}s)` : ''}`).join(' · ')}
					</div>
				)}
				{error && <div className="px-3 py-2 text-red-500">{error}</div>}
				<div className="min-h-0 flex-1 overflow-y-auto px-3 py-2 font-mono text-xs">
					{shown.length ? (
						shown.map((e) => (
							<div key={`${e.seq}${e.type}${e.ts}`}>
								<button
									className="block w-full py-0.5 text-left hover:bg-base-50 dark:hover:bg-base-850"
									onClick={() => setExpanded((x) => ({ ...x, [e.seq]: !x[e.seq] }))}
								>
									<span className="text-base-400">{clock(e.ts)}</span>
									<span className={`ml-1 font-semibold ${tone(e)}`}>{label(e)}</span>
									<span className="ml-1 whitespace-pre-wrap break-all">{summary(e)}</span>
								</button>
								{expanded[e.seq] &&
									(e.type === 'focus.model' ? (
										<ModelDetail p={e.payload} />
									) : (
										<pre className="mb-1 max-h-80 overflow-auto rounded-lg bg-base-50 p-2 dark:bg-base-850">{pretty(e.payload)}</pre>
									))}
							</div>
						))
					) : (
						<div className="py-6 text-center text-base-400">还没有事件（重启后从这里开始记录）</div>
					)}
				</div>
			</section>

			<section className="flex min-h-0 flex-col overflow-y-auto rounded-2xl border border-base-100 p-3 dark:border-base-850">
				<div className="mb-2 font-medium">现在的上下文（一个人只有一份）</div>
				{state?.enabled && (
					<>
						{MODULES.map(([k, label]) => (
							<div key={k} className="mb-2 rounded-xl border border-base-100 dark:border-base-850">
								<button className="flex w-full items-center gap-2 px-3 py-1.5 text-left" onClick={() => setOpen((o) => ({ ...o, [k]: !o[k] }))}>
									<span className="font-medium">{label}</span>
									<span className="text-xs text-base-400">{count(k)}</span>
								</button>
								{open[k] && (
									<div className="border-t border-base-100 px-3 py-2 text-xs dark:border-base-850">
										{k === 'episodes' ? (
											state.modules.episodes
												.slice()
												.reverse()
												.map((ep: any, i: number) => (
													<div key={i} className="py-0.5">
														<span className="text-base-400">{clock(ep.ts)}</span> 「{ep.chat}」{ep.text}
													</div>
												))
										) : k === 'facts' ? (
											state.modules.facts
												.slice()
												.reverse()
												.map((f: any, i: number) => (
													<div key={i} className="py-0.5">
														<span className="font-medium">{f.topic}</span>：{f.conclusion}
													</div>
												))
										) : k === 'scratch' ? (
											state.modules.scratch.map((m: any, i: number) => (
												<pre key={i} className="mb-1 whitespace-pre-wrap break-all rounded bg-base-50 p-1.5 dark:bg-base-850">
													<b>{m.role}</b> {m.content ?? ''}
													{m.tool_calls ? '\n→ ' + m.tool_calls.map((c: any) => `${c.function.name}(${c.function.arguments})`).join('\n→ ') : ''}
												</pre>
											))
										) : (
											<pre className="whitespace-pre-wrap break-all">{pretty(state.modules[k]) || '（空）'}</pre>
										)}
									</div>
								)}
							</div>
						))}
						{!!state.warmth?.length && (
							<div className="mb-2 rounded-xl border border-base-100 p-3 text-xs dark:border-base-850">
								<div className="mb-1 font-medium">别人最近对我（热情 + / 冷淡 −）</div>
								{state.warmth.map((w: any) => (
									<span key={w.person} className="mr-3">
										{w.person}: {w.value}
									</span>
								))}
							</div>
						)}
						<div className="mb-2 rounded-xl border border-base-100 p-3 text-xs dark:border-base-850">
							<div className="mb-1 font-medium">人物小档案</div>
							{state.profiles?.length ? (
								state.profiles.map((p: any, i: number) => (
									<div key={i} className="py-0.5">
										<b>{p.name}</b>：{p.profile}
									</div>
								))
							) : (
								<div className="text-base-400">还没有</div>
							)}
						</div>
						<div className="rounded-xl border border-base-100 p-3 text-xs dark:border-base-850">
							<div className="mb-1 font-medium">长期记忆（最近）</div>
							{state.memories?.length ? (
								state.memories.map((m: any, i: number) => (
									<div key={i} className="py-0.5">
										<span className="text-base-400">{clock(m.ts)}</span> [{m.kind} · 重要度 {m.importance} · 想起 {m.recalls} 次]{' '}
										{m.chat ? `「${m.chat}」` : ''}
										{m.text}
									</div>
								))
							) : (
								<div className="text-base-400">还没有</div>
							)}
						</div>
					</>
				)}
			</section>
		</div>
	);
}

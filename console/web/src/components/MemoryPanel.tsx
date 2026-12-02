// Memory blocks (standing rules per person / group, and my own), the idle-time tidy pass, and the
// semantic index. Owner edits are kept by the tidy pass.
import { useRef, useState } from 'react';
import { toast } from 'sonner';
import { twin, useTwin, type TwinMemory, type TwinMemoryBlock } from '../lib/twin';
import { errText, useInterval } from './ui';

const key = (b: TwinMemoryBlock) => `${b.scope}#${b.label}`;
const kind = (scope: string) => (scope === 'self' ? '我自己' : scope.startsWith('chat:') ? '群' : '人');
const byLabel = (by: string) =>
	by === 'owner' ? '你改过' : by === '整理' ? '空闲整理记的' : by === 'self' ? '聊天时自己记的' : by === 'auto' ? '自动总结' : by || '';
const ago = (ts: number | null | undefined) => {
	if (!ts) return '从没';
	const s = Math.round(Date.now() / 1000 - ts);
	if (s < 60) return `${s} 秒前`;
	if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
	if (s < 86400) return `${Math.round(s / 3600)} 小时前`;
	return `${Math.round(s / 86400)} 天前`;
};
const card = 'rounded-2xl border border-base-100 p-4 dark:border-base-850';

export default function MemoryPanel() {
	const inbox = useTwin((s) => s.inbox);
	const [data, setData] = useState<TwinMemory | null>(null);
	const [error, setError] = useState('');
	const [drafts, setDrafts] = useState<Record<string, string>>({});
	const [saving, setSaving] = useState<Record<string, boolean>>({});
	const [target, setTarget] = useState('');
	const [newRule, setNewRule] = useState('');
	const dataRef = useRef<TwinMemory | null>(null);

	const load = async (keepDrafts = true) => {
		try {
			const fresh = await twin.memory();
			setDrafts((old) => {
				const next = { ...old };
				for (const b of fresh.blocks) {
					const k = key(b);
					const before = dataRef.current?.blocks.find((x) => key(x) === k);
					// Keep what the owner is typing; refresh untouched blocks.
					if (!keepDrafts || next[k] === undefined || (before && next[k] === before.items.join('\n'))) next[k] = b.items.join('\n');
				}
				return next;
			});
			dataRef.current = fresh;
			setData(fresh);
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	};
	useInterval(() => load(), 15000);

	const save = async (b: TwinMemoryBlock, items?: string[]) => {
		const k = key(b);
		setSaving((s) => ({ ...s, [k]: true }));
		try {
			const lines = items ?? (drafts[k] ?? '').split('\n').map((x) => x.trim()).filter(Boolean);
			await twin.saveMemoryBlock(b.scope, lines, b.label);
			toast.success(lines.length ? '已保存（空闲整理不会删你改过的）' : '已清空');
			setDrafts((d) => ({ ...d, [k]: lines.join('\n') }));
			await load(false);
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setSaving((s) => ({ ...s, [k]: false }));
		}
	};

	const targets = [
		{ scope: 'self', name: '我自己（所有聊天都照做）' },
		...(inbox?.chats ?? []).map((c) => ({
			scope: c.chat.endsWith('@chatroom') ? `chat:${c.channel}|${c.chat}` : `person:${c.chat}`,
			name: `${c.chat.endsWith('@chatroom') ? '群' : '人'}：${c.title}`
		}))
	];

	const addRule = async () => {
		const text = newRule.trim();
		if (!target || !text) return;
		const existing = data?.blocks.find((b) => b.scope === target);
		const label = target === 'self' ? 'persona' : 'rules';
		try {
			await twin.saveMemoryBlock(target, [...(existing?.items ?? []), text], label);
			setNewRule('');
			toast.success('加上了');
			await load(false);
		} catch (e) {
			toast.error(errText(e));
		}
	};

	const tidy = async () => {
		try {
			const r = await twin.tidyMemory();
			toast.success(r.started ? '开始整理了，过一会儿刷新看看' : r.note || '没有需要整理的新消息');
			setTimeout(() => load(), 4000);
		} catch (e) {
			toast.error(errText(e));
		}
	};

	// What each chat likes to talk about is managed on the 主动 tab; here only the rules.
	const blocks = (data?.blocks ?? []).filter((b) => b.label !== 'interests');
	if (!data) return <div className="mx-auto max-w-5xl p-4 text-sm text-base-400">{error || '读取中…'}</div>;
	return (
		<div className="mx-auto max-w-5xl p-4 text-sm">
			<div className="grid gap-3 md:grid-cols-2">
				<section className={card}>
					<h3 className="mb-2 flex items-center gap-2 font-medium">
						空闲整理
						<button
							className="ml-auto rounded-lg border border-base-200 px-2 py-0.5 text-xs disabled:opacity-40 dark:border-base-800"
							disabled={data.tidying}
							onClick={tidy}
						>
							{data.tidying ? '整理中…' : '现在就整理'}
						</button>
					</h3>
					<div className="text-xs text-base-500">
						{data.tidy_minutes > 0
							? `安静 ${data.tidy_minutes} 分钟后，把最近有新消息的聊天里对方明确提的长期要求记成规矩（角色扮演里的设定不记）。上次：${ago(data.last_tidy)}`
							: '已关闭（设置 › 说话与节奏 › 空闲整理记忆）。按钮仍然可以手动整理。'}
					</div>
					{!!data.consolidated.length && (
						<ul className="mt-2 space-y-0.5 text-xs">
							{data.consolidated.slice(0, 8).map((c) => (
								<li key={c.chat} className="flex gap-2">
									<span className="truncate">{c.name}</span>
									<span className="ml-auto shrink-0 text-base-400">整理到 {ago(c.through)}</span>
								</li>
							))}
						</ul>
					)}
				</section>

				<section className={card}>
					<h3 className="mb-2 font-medium">按意思回想（本地向量）</h3>
					{!data.embeddings.enabled ? (
						<div className="text-xs text-base-500">已关闭（设置 › 说话与节奏 › 按意思回想）。只用字面匹配。</div>
					) : (
						<div className="text-xs text-base-500">
							<div className="font-mono">{data.embeddings.model}</div>
							<div>
								{data.embeddings.ready ? '已加载' : data.embeddings.failed ? `没加载：${data.embeddings.failed}` : '加载中'} · 记忆{' '}
								{data.embeddings.vectors.memory ?? 0} 条 · 知识 {data.embeddings.vectors.knowledge ?? 0} 条
							</div>
							<div className="mt-1 text-[11px] text-base-400">回想时取字面重合和意思相近里更强的那个；新记忆在空闲时补进索引。</div>
						</div>
					)}
				</section>
			</div>

			<section className={`mt-3 ${card}`}>
				<h3 className="mb-2 font-medium">加一条规矩</h3>
				<div className="flex flex-col gap-2 sm:flex-row">
					<select
						className="rounded-lg border border-base-200 bg-transparent px-2 py-1.5 outline-none sm:w-64 dark:border-base-800"
						value={target}
						onChange={(e) => setTarget(e.currentTarget.value)}
					>
						<option value="">选对谁…</option>
						{targets.map((t) => (
							<option key={t.scope} value={t.scope}>
								{t.name}
							</option>
						))}
					</select>
					<input
						className="flex-1 rounded-lg border border-base-200 bg-transparent px-2 py-1.5 outline-none dark:border-base-800"
						placeholder="比如：和ta聊天不加括号动作描写"
						value={newRule}
						onChange={(e) => setNewRule(e.currentTarget.value)}
						onKeyDown={(e) => e.key === 'Enter' && addRule()}
					/>
					<button
						className="rounded-lg bg-base-900 px-3 py-1.5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
						disabled={!target || !newRule.trim()}
						onClick={addRule}
					>
						加上
					</button>
				</div>
			</section>

			<section className="mt-3">
				<h3 className="mb-2 font-medium">
					记忆块 <span className="text-xs font-normal text-base-500">每行一条；写回复时带上并照做；空闲整理只会往你改过的块里加，不会删。每个聊天爱聊什么在「主动」页。</span>
				</h3>
				{!blocks.length ? (
					<div className="rounded-2xl border border-dashed border-base-200 p-4 text-xs text-base-400 dark:border-base-800">还没有记下任何规矩。</div>
				) : (
					<div className="grid gap-3 md:grid-cols-2">
						{blocks.map((b) => {
							const k = key(b);
							return (
								<div key={k} className="rounded-2xl border border-base-100 p-3 dark:border-base-850">
									<div className="mb-1 flex items-center gap-2">
										<span className="rounded bg-base-100 px-1.5 text-[11px] dark:bg-base-850">{kind(b.scope)}</span>
										<span className="truncate font-medium">{b.name}</span>
										<span className="ml-auto shrink-0 text-[11px] text-base-400">
											{byLabel(b.by)} · {ago(b.updated)}
										</span>
									</div>
									<textarea
										className="w-full resize-y rounded-lg border border-base-200 bg-transparent px-2 py-1.5 text-sm outline-none dark:border-base-800"
										rows={Math.min(6, Math.max(2, (drafts[k] ?? '').split('\n').length))}
										value={drafts[k] ?? ''}
										onChange={(e) => setDrafts((d) => ({ ...d, [k]: e.currentTarget.value }))}
									></textarea>
									<div className="mt-1 flex gap-2">
										<button
											className="rounded-lg border border-base-200 px-2 py-0.5 text-xs disabled:opacity-40 dark:border-base-800"
											disabled={saving[k] || drafts[k] === b.items.join('\n')}
											onClick={() => save(b)}
										>
											保存
										</button>
										<button className="text-xs text-red-500 hover:underline" disabled={saving[k]} onClick={() => save(b, [])}>
											清空
										</button>
										<span className="ml-auto self-center font-mono text-[10px] text-base-400">{b.scope}</span>
									</div>
								</div>
							);
						})}
					</div>
				)}
			</section>
		</div>
	);
}

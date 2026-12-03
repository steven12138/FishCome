// The agent's intentions (docs/INTENTIONS.md): the open ones in the order it sees them every turn,
// and the ones that ended lately.
import { useState } from 'react';
import { clock } from '../lib/twin';

const KIND: Record<string, string> = { once: '一次', repeat: '反复', when: '条件' };
const STATUS: Record<string, [string, string]> = {
	pending: ['等着办', 'bg-base-100 text-base-600 dark:bg-base-850 dark:text-base-300'],
	waiting: ['推迟了', 'bg-sky-100 text-sky-700 dark:bg-sky-950 dark:text-sky-300'],
	active: ['刚叫过', 'bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300'],
	stalled: ['卡住了', 'bg-rose-100 text-rose-700 dark:bg-rose-950 dark:text-rose-300'],
	done: ['办了', 'text-emerald-600 dark:text-emerald-400'],
	cancelled: ['不做了', 'text-base-400'],
	expired: ['过期了', 'text-base-400']
};

const span = (seconds: number): string => {
	const s = Math.abs(seconds);
	if (s < 3600) return `${Math.max(1, Math.round(s / 60))} 分钟`;
	if (s < 86400) return `${+(s / 3600).toFixed(1)} 小时`;
	return `${+(s / 86400).toFixed(1)} 天`;
};

function timing(t: any, now: number): string[] {
	const out: string[] = [];
	if (t.status === 'stalled') out.push(`叫了 ${t.attempts ?? 0} 次都没做`);
	else if (t.trigger === 'time' && t.due_ts) out.push(t.due_ts <= now ? '到点了' : `${clock(t.due_ts)} 到点`);
	if (t.kind === 'repeat') {
		if (t.last_done) {
			const since = now - t.last_done;
			out.push(`上次 ${span(since)}前，共 ${t.done_count} 次` + (!t.every_s || since >= t.every_s ? '，可以再做' : ''));
		} else out.push('还没做过');
	}
	if (t.attempts && t.status !== 'stalled') out.push(`叫过 ${t.attempts} 次`);
	if (t.until_ts) out.push(t.until_ts > now ? `${span(t.until_ts - now)}后过期` : '已过期限');
	return out;
}

function Item({ t, now }: { t: any; now: number }) {
	const [open, setOpen] = useState(false);
	const [label, tone] = STATUS[t.status] ?? [t.status, ''];
	const kind = t.kind === 'repeat' && t.every_s ? `反复 · 至少隔 ${span(t.every_s)}` : KIND[t.kind] ?? t.kind;
	const target = t.target_chat ? t.title || t.target_chat : '自己的事';
	const fromElsewhere = t.source_chat && (t.source_chat !== t.target_chat || t.source_channel !== t.target_channel);
	const extra = t.material || t.condition || t.source_name;
	return (
		<div className="border-b border-base-100 py-1.5 text-xs last:border-0 dark:border-base-850">
			<div className="flex items-start gap-2">
				<span className="w-7 shrink-0 tabular-nums text-base-400">#{t.id}</span>
				<span className={`shrink-0 rounded px-1.5 text-[11px] ${tone}`}>{label}</span>
				<div className={`min-w-0 flex-1 ${extra ? 'cursor-pointer' : ''}`} onClick={() => extra && setOpen(!open)}>
					<div>{t.text}</div>
					<div className="mt-0.5 text-[11px] text-base-400">
						{kind} · → {target}
						{timing(t, now).map((x) => ` · ${x}`)} · 记于 {clock(t.ts)}
						{extra && <span className="ml-1 underline">{open ? '收起' : '详情'}</span>}
					</div>
					{open && (
						<div className="mt-1 space-y-0.5 rounded-lg bg-base-50 p-2 text-[11px] text-base-600 dark:bg-base-900 dark:text-base-300">
							{t.condition && <div>条件：{t.condition}</div>}
							{t.material && <div className="whitespace-pre-wrap break-words">要带的：{t.material}</div>}
							{t.source_name && (
								<div>
									谁提的：{t.source_name}
									{fromElsewhere && '（在别的聊天提的，去办时不说来源）'}
								</div>
							)}
						</div>
					)}
				</div>
			</div>
		</div>
	);
}

export default function IntentionsCard({ open, closed, now }: { open: any[]; closed: any[]; now?: number }) {
	const [showClosed, setShowClosed] = useState(false);
	const at = now ?? Date.now() / 1000;
	return (
		<section className="rounded-2xl border border-base-100 p-4 dark:border-base-850">
			<h3 className="mb-1 font-medium">我的打算</h3>
			<div className="mb-2 text-[11px] text-base-400">
				它每一轮都会看到这张清单，顺序也一样（到点/卡住的在前）。到点的会把它带到目标聊天，看了再决定说不说。
			</div>
			{open.length ? (
				open.map((t) => <Item key={t.id} t={t} now={at} />)
			) : (
				<div className="text-xs text-base-400">现在没有没办完的打算</div>
			)}
			{!!closed.length && (
				<div className="mt-2">
					<button className="text-[11px] text-base-400 underline" onClick={() => setShowClosed(!showClosed)}>
						{showClosed ? '收起' : `最近三天结束的 ${closed.length} 件`}
					</button>
					{showClosed &&
						closed.map((t) => {
							const [label, tone] = STATUS[t.status] ?? [t.status, ''];
							return (
								<div key={t.id} className="flex gap-2 py-0.5 text-[11px]">
									<span className="w-7 shrink-0 tabular-nums text-base-400">#{t.id}</span>
									<span className={`w-10 shrink-0 ${tone}`}>{label}</span>
									<span className="min-w-0 flex-1 truncate text-base-500" title={t.text}>
										{t.text}
									</span>
									<span className="shrink-0 text-base-400">
										{t.title ? `${t.title} · ` : ''}
										{clock(t.done_ts)}
									</span>
								</div>
							);
						})}
				</div>
			)}
		</section>
	);
}

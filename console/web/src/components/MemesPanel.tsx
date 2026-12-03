// The sticker shelf (focus/emoji.py): stickers received in chats, ones kept on purpose, and drawings.
// The owner can see what it picks from, add a note on when one fits, and take bad ones off.
import { useState } from 'react';
import { toast } from 'sonner';
import { twin, clock } from '../lib/twin';
import { ConfirmDialog, errText, useInterval } from './ui';

const card = 'rounded-2xl border border-base-100 p-4 dark:border-base-850';
const TONE: Record<string, string> = {
	received: 'bg-base-100 text-base-600 dark:bg-base-850 dark:text-base-300',
	kept: 'bg-amber-100 text-amber-700 dark:bg-amber-950 dark:text-amber-300',
	drawn: 'bg-violet-100 text-violet-700 dark:bg-violet-950 dark:text-violet-300'
};
type Sort = 'used' | 'new' | 'seen';
const NOTE_BY: Record<string, string> = { ai: 'AI 根据聊天总结的', self: '它存的时候写的', owner: '你写的' };

export default function MemesPanel() {
	const [data, setData] = useState<any>(null);
	const [error, setError] = useState('');
	const [source, setSource] = useState('');
	const [query, setQuery] = useState('');
	const [sort, setSort] = useState<Sort>('used');
	const [picked, setPicked] = useState<any>(null);
	const [note, setNote] = useState('');
	const [busy, setBusy] = useState(false);
	const [confirming, setConfirming] = useState(false);

	const load = async () => {
		try {
			setData(await twin.memes());
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	};
	useInterval(load, 15000);

	const memes: any[] = data?.memes ?? [];
	const sources: Record<string, string> = data?.sources ?? {};
	const counts: Record<string, number> = {};
	for (const m of memes) counts[m.source] = (counts[m.source] ?? 0) + 1;
	const q = query.trim().toLowerCase();
	const shown = memes
		.filter((m) => !source || m.source === source)
		.filter((m) => !q || `${m.description} ${m.note} ${(m.chats ?? []).join(' ')}`.toLowerCase().includes(q))
		.sort((a, b) =>
			sort === 'new' ? b.added - a.added : sort === 'seen' ? b.seen - a.seen || b.uses - a.uses : b.uses - a.uses || b.seen - a.seen
		);
	const now = Date.now() / 1000;
	const resting = (m: any) => m.last_used && now - m.last_used < (data?.rest_hours ?? 6) * 3600;

	const open = (m: any) => {
		setPicked(m);
		setNote(m.note ?? '');
	};
	const saveNote = async () => {
		setBusy(true);
		try {
			await twin.setMemeNote(picked.id, note);
			toast.success('备注存好了，挑表情时会一起参考');
			setPicked({ ...picked, note, note_by: note.trim() ? 'owner' : '' });
			await load();
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy(false);
		}
	};
	const renote = async () => {
		setBusy(true);
		try {
			const r = await twin.renoteMeme(picked.id);
			setPicked({ ...picked, note: r.note, note_by: r.note_by });
			setNote(r.note);
			toast.success('AI 重新总结了');
			await load();
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy(false);
		}
	};
	const remove = async () => {
		setBusy(true);
		try {
			await twin.deleteMeme(picked.id);
			toast.success(`#${picked.id} 删掉了`);
			setPicked(null);
			await load();
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy(false);
		}
	};

	return (
		<div className="mx-auto grid max-w-7xl items-start gap-4 p-4 text-sm lg:grid-cols-[minmax(0,8fr)_minmax(0,4fr)]">
			<ConfirmDialog
				show={confirming && !!picked}
				title={`彻底删除表情 #${picked?.id ?? ''}？`}
				message="会从表情库里删掉，图片文件也一起删，它以后不会再用这张。聊天记录里发过这张的那条消息会显示不出图。删了就找不回来了。"
				confirmLabel="删除"
				onConfirm={remove}
				onClose={() => setConfirming(false)}
			/>
			{error && <div className="text-red-500 lg:col-span-2">{error}</div>}
			<section className={card}>
				<div className="mb-1 flex flex-wrap items-center gap-2">
					<h3 className="font-medium">表情库</h3>
					<span className="text-[11px] text-base-400">共 {memes.length} 张</span>
					<div className="ml-auto flex flex-wrap items-center gap-1 text-[11px]">
						{[['', '全部'], ...Object.entries(sources)].map(([k, label]) => (
							<button
								key={k}
								className={`rounded-full px-2 py-0.5 ${source === k ? 'bg-base-800 text-white dark:bg-base-100 dark:text-base-900' : 'bg-base-100 dark:bg-base-850'}`}
								onClick={() => setSource(k)}
							>
								{label} {k ? counts[k] ?? 0 : memes.length}
							</button>
						))}
					</div>
				</div>
				<div className="mb-3 text-[11px] text-base-400">
					它只从聊天里攒表情：别人发过的会自动收进来，自己存的（save_meme）和自己画的（draw_meme）排得靠前一点。挑哪张按描述和备注的意思来；刚发过的 {data?.rest_hours ?? 6} 小时内不会自动再挑。
				</div>
				<div className="mb-3 flex gap-2">
					<input
						className="min-w-0 flex-1 rounded-lg border border-base-200 bg-transparent px-2 py-1 text-xs dark:border-base-800"
						placeholder="搜描述、备注、来自哪个群"
						value={query}
						onChange={(e) => setQuery(e.target.value)}
					/>
					<select
						className="rounded-lg border border-base-200 bg-transparent px-2 py-1 text-xs dark:border-base-800"
						value={sort}
						onChange={(e) => setSort(e.target.value as Sort)}
					>
						<option value="used">用得多的在前</option>
						<option value="seen">群里见得多的在前</option>
						<option value="new">新收的在前</option>
					</select>
				</div>
				{data && !data.available ? (
					<div className="text-xs text-base-400">主循环还没启动，表情库暂时看不到</div>
				) : shown.length ? (
					<div className="grid grid-cols-[repeat(auto-fill,minmax(7rem,1fr))] gap-2">
						{shown.map((m) => (
							<button
								key={m.id}
								className={`group flex flex-col overflow-hidden rounded-xl border text-left text-[11px] hover:border-base-400 ${picked?.id === m.id ? 'border-base-700 dark:border-base-200' : 'border-base-100 dark:border-base-850'}`}
								onClick={() => open(m)}
								title={m.description}
							>
								<div className="flex aspect-square items-center justify-center bg-base-50 dark:bg-base-900">
									<img src={twin.memeImage(m.image)} loading="lazy" className="max-h-full max-w-full object-contain" alt={m.description} />
								</div>
								<div className="flex items-center gap-1 px-1.5 py-1">
									<span className="shrink-0 tabular-nums text-base-400">#{m.id}</span>
									<span className={`shrink-0 whitespace-nowrap rounded px-1 ${TONE[m.source] ?? ''}`}>{sources[m.source] ?? m.source}</span>
									<span className="ml-auto truncate whitespace-nowrap text-base-400">
										{m.uses ? `用${m.uses}` : ''}
										{m.uses && m.seen > 1 ? '·' : ''}
										{m.seen > 1 ? `见${m.seen}` : ''}
									</span>
								</div>
								<div className="line-clamp-2 px-1.5 pb-1.5 text-base-500">{m.note || m.description}</div>
							</button>
						))}
					</div>
				) : (
					<div className="text-xs text-base-400">{memes.length ? '没有符合的' : '还没有表情（聊天里收到表情后会自动收进来）'}</div>
				)}
			</section>
			<section className={`${card} lg:sticky lg:top-4`}>
				{picked ? (
					<div className="flex flex-col gap-2 text-xs">
						<div className="flex items-center gap-2">
							<h3 className="text-sm font-medium">#{picked.id}</h3>
							<span className={`rounded px-1.5 text-[11px] ${TONE[picked.source] ?? ''}`}>{sources[picked.source] ?? picked.source}</span>
							{resting(picked) && <span className="text-[11px] text-base-400">刚发过，暂时不会自动挑</span>}
							<button className="ml-auto text-base-400 hover:text-base-600" onClick={() => setPicked(null)}>
								关闭
							</button>
						</div>
						<div className="flex max-h-72 items-center justify-center rounded-xl bg-base-50 p-2 dark:bg-base-900">
							<img src={twin.memeImage(picked.image)} className="max-h-64 max-w-full object-contain" alt={picked.description} />
						</div>
						<div>
							<span className="text-base-400">它看到的：</span>
							{picked.description || '（没有描述）'}
						</div>
						<div className="text-base-400">
							{picked.chats?.length ? `出现在：${picked.chats.join('、')} · ` : ''}
							{picked.seen ? `群里见过 ${picked.seen} 次 · ` : ''}
							{picked.uses ? `自己发过 ${picked.uses} 次，上次 ${clock(picked.last_used)}` : '自己还没发过'}
							{picked.added ? ` · 收进来 ${clock(picked.added)}` : ''}
						</div>
						<label className="mt-1 text-base-500">
							什么时候用（挑表情时会参考）
							<span className="ml-1 text-base-400">
								{picked.note_by ? `· ${NOTE_BY[picked.note_by] ?? picked.note_by}` : picked.note ? '' : '· 还没写，空闲时 AI 会根据它在聊天里怎么被用来总结'}
							</span>
						</label>
						<textarea
							className="min-h-16 rounded-lg border border-base-200 bg-transparent p-2 dark:border-base-800"
							value={note}
							maxLength={200}
							placeholder="比如：被夸的时候、装傻的时候"
							onChange={(e) => setNote(e.target.value)}
						/>
						<div className="flex gap-2">
							<button
								className="rounded-lg bg-base-800 px-3 py-1 text-white disabled:opacity-50 dark:bg-base-100 dark:text-base-900"
								disabled={busy || note === (picked.note ?? '')}
								onClick={saveNote}
							>
								保存
							</button>
							<button
								className="rounded-lg bg-base-100 px-3 py-1 disabled:opacity-50 dark:bg-base-850"
								disabled={busy}
								onClick={renote}
							>
								{busy ? '…' : '让 AI 重新总结'}
							</button>
							<button className="ml-auto rounded-lg px-3 py-1 text-red-600 hover:bg-red-50 disabled:opacity-50 dark:hover:bg-red-950" disabled={busy} onClick={() => setConfirming(true)}>
								彻底删除
							</button>
						</div>
					</div>
				) : (
					<div className="text-xs text-base-400">点一张表情看详情：它怎么理解这张图、在哪些群出现过、发过几次；“什么时候用”空闲时会由 AI 根据它在聊天里怎么被用来总结，你也可以自己改；不合适的可以彻底删掉。</div>
				)}
			</section>
		</div>
	);
}

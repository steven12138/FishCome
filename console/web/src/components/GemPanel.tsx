// The fine-tuned model (docs/FINETUNE.md): whether its local server is up, which files it uses,
// and a box to see what it would say in a chat right now — nothing is sent from here.
import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { twin, useTwin, type TwinGem, type TwinGemTry } from '../lib/twin';
import { errText } from './ui';

const inputCls = 'h-10 rounded-lg border border-base-200 bg-transparent px-3 outline-none focus:border-sky-400 dark:border-base-700';
const btn = 'rounded-lg border border-base-200 px-3 py-1.5 text-sm hover:bg-base-50 disabled:opacity-50 dark:border-base-700 dark:hover:bg-base-850';

export default function GemPanel({ draft, setValue }: { draft: Record<string, any>; setValue: (name: string, value: any) => void }) {
	const [gem, setGem] = useState<TwinGem | null>(null);
	const [chat, setChat] = useState('');
	const [meaning, setMeaning] = useState('');
	const [trying, setTrying] = useState(false);
	const [tried, setTried] = useState<TwinGemTry | null>(null);
	const [showPrompt, setShowPrompt] = useState(false);
	const chats = useTwin((s) => s.inbox?.chats ?? []).filter((c) => c.channel === 'wechat');

	useEffect(() => {
		let alive = true;
		let timer: ReturnType<typeof setTimeout>;
		const load = async () => {
			try {
				const g = await twin.gem();
				if (alive) setGem(g);
			} catch {
				/* the bridge may be restarting */
			}
			if (alive) timer = setTimeout(load, 4000);
		};
		load();
		return () => {
			alive = false;
			clearTimeout(timer);
		};
	}, []);

	if (!gem) return <div className="text-xs text-base-400">读取微调模型状态…</div>;
	if (!gem.ok) return <div className="text-xs text-base-400">{gem.error}</div>;

	const state = !gem.enabled
		? { dot: 'bg-base-300', text: '关着（没占显存）' }
		: gem.ready
			? { dot: 'bg-emerald-500', text: `在跑 · 能用${gem.pid ? ` · pid ${gem.pid}` : ''}` }
			: gem.pid
				? { dot: 'bg-amber-400 animate-pulse', text: '正在加载模型…（这期间照旧用「写回复」模型）' }
				: !gem.model.exists && gem.managed === false
					? { dot: 'bg-red-500', text: `找不到模型文件 ${gem.model.value}` }
					: { dot: 'bg-red-500', text: '服务没起来，看下面的日志' };

	const run = async () => {
		if (!chat) return toast.error('先选一个聊天');
		const [channel, id] = chat.split('\u0000');
		setTrying(true);
		try {
			setTried(await twin.gemTry(channel, id, meaning));
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setTrying(false);
		}
	};
	const restart = async () => {
		try {
			toast.success(`重新加载：${(await twin.gemRestart()).result}`);
		} catch (e) {
			toast.error(errText(e));
		}
	};

	return (
		<div className="mt-2 mb-3 flex flex-col gap-3">
			<div className="flex flex-wrap items-center gap-2 rounded-xl border border-base-200 px-4 py-3 text-sm dark:border-base-800">
				<span className={`h-2.5 w-2.5 rounded-full ${state.dot}`}></span>
				<span>{state.text}</span>
				<span className="text-xs text-base-400">
					· {gem.version} · {gem.model.exists ? `${gem.model.value}（${gem.model.mb} MB）` : '没有模型文件'}
					{gem.mmproj.exists ? ' · 能看图' : ' · 不看图'} · 主人表情 {gem.stickers.files}/{gem.stickers.named}
				</span>
				{gem.enabled && gem.managed && (
					<button className={`ml-auto ${btn}`} onClick={restart}>
						重新加载
					</button>
				)}
			</div>

			{!!gem.found.length && (
				<div className="text-xs text-base-500">
					<div className="mb-1">data/gem/ 里的模型（点一下填进下面，保存后生效）：</div>
					<div className="flex flex-wrap gap-2">
						{gem.found.map((f) => {
							const on = draft['gem.model_file'] === f.value;
							return (
								<button
									key={f.value}
									className={`rounded-lg border px-2 py-1 ${on ? 'border-sky-400 text-sky-600' : 'border-base-200 dark:border-base-700'}`}
									onClick={() => {
										setValue('gem.model_file', f.value);
										if (f.mmproj) setValue('gem.mmproj_file', f.mmproj);
										if (/-v1[-.]/.test(f.value)) setValue('gem.version', 'v1');
										else if (/-v2[-.]/.test(f.value)) setValue('gem.version', 'v2');
									}}
								>
									{f.value.split('/').pop()} · {f.mb} MB
								</button>
							);
						})}
					</div>
				</div>
			)}

			{gem.enabled && (
				<div className="rounded-xl border border-base-200 p-4 dark:border-base-800">
					<div className="mb-2 text-sm font-medium">试一下（只看它会怎么说，不会发出去）</div>
					<div className="flex flex-col gap-2">
						<select className={inputCls} value={chat} onChange={(e) => setChat(e.currentTarget.value)}>
							<option value="">选一个聊天…</option>
							{chats.map((c) => (
								<option key={c.channel + c.chat} value={`${c.channel}\u0000${c.chat}`}>
									{c.title || c.chat}
								</option>
							))}
						</select>
						{gem.version !== 'v1' && (
							<input
								className={inputCls}
								placeholder="要说的意思（空着 = 看它的第一反应）"
								value={meaning}
								onChange={(e) => setMeaning(e.currentTarget.value)}
							/>
						)}
						<div className="flex items-center gap-2">
							<button className={btn} disabled={trying || !gem.ready} onClick={run}>
								{trying ? '在写…' : gem.version === 'v1' || !meaning ? '它会怎么接' : '用主人的说法说'}
							</button>
							{tried && (
								<span className="text-xs text-base-400">
									{tried.seconds}s · 输入 {tried.usage.prompt_tokens} token（缓存 {tried.usage.cached_tokens ?? 0}）
								</span>
							)}
						</div>
						{tried && (
							<div className="rounded-lg bg-base-50 p-3 text-sm dark:bg-base-850">
								{tried.skip ? (
									<div className="text-base-500">它觉得这时候主人不会接话（[不回]）</div>
								) : tried.lines.length ? (
									tried.lines.map((l, i) => (
										<div key={i} className="flex gap-2">
											<span className="w-12 shrink-0 text-right text-xs tabular-nums text-base-400">
												{tried.gaps[i] == null ? '' : `+${tried.gaps[i]}s`}
											</span>
											<span>{tried.stickers[String(i)] ? `${l}（发原图）` : l}</span>
										</div>
									))
								) : (
									<div className="text-base-500">没写出能发的东西</div>
								)}
								{!!tried.dropped.length && <div className="mt-1 text-xs text-base-400">丢掉（发不了）：{tried.dropped.join('、')}</div>}
								<button className="mt-2 text-xs text-sky-600" onClick={() => setShowPrompt((v) => !v)}>
									{showPrompt ? '收起' : '看它看到的上下文'}
								</button>
								{showPrompt && (
									<pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap text-xs text-base-500">
										{tried.prompt.map((m) => `[${m.role}]\n${m.content}`).join('\n\n')}
									</pre>
								)}
							</div>
						)}
					</div>
				</div>
			)}

			{gem.enabled && !!gem.log.length && (
				<details className="text-xs">
					<summary className="cursor-pointer text-base-400">模型服务日志（data/logs/gem.log）</summary>
					<pre className="mt-1 max-h-60 overflow-auto whitespace-pre-wrap text-base-500">{gem.log.join('\n')}</pre>
				</details>
			)}
		</div>
	);
}

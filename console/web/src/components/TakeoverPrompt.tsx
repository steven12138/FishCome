// Global prompt while Twin holds a new private message: "我来接管 / 让 agent 回 / 忽略", with the
// remaining hold time. Also raises a browser notification and flashes the tab title for new holds,
// previews and alerts.
import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { twin, onTwinEvent, refreshTwin, pendingOf, getState, setSelected, setTab, useTwin, type TwinPending } from '../lib/twin';
import { errText } from './ui';

const goChats = () => setTab('chats');

export default function TakeoverPrompt() {
	const pending = useTwin((s) => pendingOf(s.inbox));
	const deadlines = useRef(new Map<string, number>());
	const totals = useRef(new Map<string, number>());
	const [now, setNow] = useState(Date.now());
	const [busy, setBusy] = useState<Record<string, boolean>>({});

	for (const p of pending) {
		if (!deadlines.current.has(p.id)) {
			deadlines.current.set(p.id, Date.now() + p.remaining * 1000);
			totals.current.set(p.id, Math.max(1, p.remaining));
		}
	}
	const left = (p: TwinPending) => Math.max(0, Math.ceil(((deadlines.current.get(p.id) ?? now) - now) / 1000));

	useEffect(() => {
		const ticker = setInterval(() => setNow(Date.now()), 250);
		let originalTitle = '';
		let flashing: ReturnType<typeof setInterval> | null = null;
		const flash = (text: string) => {
			if (document.visibilityState === 'visible' || flashing) return;
			originalTitle = document.title;
			let on = false;
			flashing = setInterval(() => {
				document.title = (on = !on) ? text : originalTitle;
			}, 1000);
		};
		const stopFlash = () => {
			if (flashing) {
				clearInterval(flashing);
				flashing = null;
				document.title = originalTitle;
			}
		};
		const notify = (title: string, body: string, tag: string) => {
			try {
				if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
					const n = new Notification(title, { body, tag, silent: true });
					n.onclick = () => {
						window.focus();
						n.close();
					};
				}
			} catch {
				/* notifications unavailable */
			}
		};
		document.addEventListener('visibilitychange', stopFlash);
		const unlisten = onTwinEvent((event) => {
			if (event.type === 'alert') {
				const a = event.alert;
				notify(`需要你本人：${a.title}`, a.reason, `alert-${a.id}`);
				flash(`【需要你】${a.title}`);
				toast.warning(`需要你本人：${a.title} — ${a.reason}`, { duration: 20000 });
				return;
			}
			if (event.type === 'pending') {
				const p = event.pending;
				notify(`${p.title} 发来消息`, `${p.text}\n${p.remaining}s 内不处理就交给 agent`, p.id);
				flash(`【新消息】${p.title}`);
			} else {
				const { chat, preview } = event;
				notify(`agent 想回 ${chat.title}`, preview.text, `${chat.chat}:${preview.msg_id}`);
				flash(`【待审批】${chat.title}`);
				if (getState().tab !== 'chats') {
					toast(`agent 想回 ${chat.title}：${preview.text}`, {
						action: {
							label: '去审批',
							onClick: () => {
								setSelected({ channel: chat.channel, chat: chat.chat });
								goChats();
							}
						}
					});
				}
			}
		});
		return () => {
			unlisten();
			clearInterval(ticker);
			stopFlash();
			document.removeEventListener('visibilitychange', stopFlash);
		};
	}, []);

	const decide = async (p: TwinPending, action: 'takeover' | 'agent' | 'ignore') => {
		setBusy((b) => ({ ...b, [p.id]: true }));
		try {
			await twin.decide(p.id, action);
			if (action === 'takeover') {
				setSelected({ channel: p.channel, chat: p.chat });
				goChats();
			}
		} catch (e) {
			toast.error(`${p.title}: ${errText(e)}`);
		} finally {
			setBusy((b) => ({ ...b, [p.id]: false }));
			refreshTwin();
		}
	};

	if (!pending.length) return null;
	return (
		<div className="fixed bottom-4 right-4 z-[9999] flex w-[22rem] max-w-[calc(100vw-2rem)] flex-col gap-2" role="region" aria-label="Twin 新消息">
			{pending.map((p) => {
				const seconds = left(p);
				return (
					<div
						key={p.id}
						className="overflow-hidden rounded-2xl border border-base-200 bg-white/95 shadow-xl backdrop-blur dark:border-base-800 dark:bg-base-900/95"
					>
						<div className="h-1 bg-base-100 dark:bg-base-800">
							<div
								className="h-full bg-amber-500 transition-[width] duration-200 ease-linear"
								style={{ width: `${Math.min(100, (seconds / (totals.current.get(p.id) ?? 20)) * 100)}%` }}
							></div>
						</div>
						<div className="px-4 pb-3 pt-3">
							<div className="flex items-baseline justify-between gap-2">
								<div className="truncate text-sm font-medium">
									{p.title}
									<span className="ml-1 text-xs font-normal text-base-500">{p.channel}</span>
								</div>
								<div className="shrink-0 text-xs tabular-nums text-base-500" title="到时自动交给 agent">
									{seconds}s → agent
								</div>
							</div>
							<div className="mt-1.5 max-h-28 space-y-1 overflow-y-auto text-sm text-base-700 dark:text-base-300">
								{p.messages.map((m) => (
									<div key={m.id} className="break-words">
										{m.kind === 'text' ? m.text : `[${m.kind}] ${m.text}`}
									</div>
								))}
							</div>
							<div className="mt-3 flex gap-1.5 text-xs">
								<button
									className="flex-1 rounded-lg bg-base-900 px-2 py-1.5 font-medium text-white hover:bg-base-700 disabled:opacity-50 dark:bg-base-100 dark:text-base-900 dark:hover:bg-white"
									disabled={busy[p.id]}
									onClick={() => decide(p, 'takeover')}
								>
									我来接管
								</button>
								<button
									className="flex-1 rounded-lg bg-base-100 px-2 py-1.5 hover:bg-base-200 disabled:opacity-50 dark:bg-base-800 dark:hover:bg-base-700"
									disabled={busy[p.id]}
									onClick={() => decide(p, 'agent')}
								>
									让 agent 回
								</button>
								<button
									className="rounded-lg px-2 py-1.5 text-base-500 hover:bg-base-100 disabled:opacity-50 dark:hover:bg-base-800"
									disabled={busy[p.id]}
									onClick={() => decide(p, 'ignore')}
								>
									忽略
								</button>
							</div>
						</div>
					</div>
				);
			})}
		</div>
	);
}

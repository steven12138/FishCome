import { clock, takeoverRemaining, type Key, type TwinChat } from '../lib/twin';
import { useNow } from './ui';

const rank = (c: TwinChat) => (c.pending ? 2 : 0) + (c.previews?.length ? 1 : 0);

const lastLine = (c: TwinChat) => {
	if (!c.last) return '还没有消息';
	const who = c.last.outgoing ? (c.last.by_agent ? 'agent: ' : '我: ') : c.last.is_group ? `${c.last.sender_name}: ` : '';
	const body = ['text', 'notification'].includes(c.last.kind) ? c.last.text : `[${c.last.kind}]`;
	return who + body;
};

export default function ChatList({
	chats,
	selected,
	onSelect
}: {
	chats: TwinChat[];
	selected: Key | null;
	onSelect: (k: Key) => void;
}) {
	const now = useNow();
	const ordered = [...chats].sort((a, b) => rank(b) - rank(a) || (b.last?.ts ?? 0) - (a.last?.ts ?? 0));
	return (
		<div className="py-1">
			{ordered.map((c) => {
				const active = selected?.channel === c.channel && selected?.chat === c.chat;
				const remaining = takeoverRemaining(c.takeover_until, now);
				return (
					<button
						key={`${c.channel}:${c.chat}`}
						className={`flex w-full flex-col gap-0.5 px-3 py-2 text-left transition ${
							active ? 'bg-base-100 dark:bg-base-850' : 'hover:bg-base-50 dark:hover:bg-base-900'
						}`}
						onClick={() => onSelect({ channel: c.channel, chat: c.chat })}
					>
						<div className="flex items-center gap-1.5">
							<span className="truncate text-sm font-medium">{c.title}</span>
							{(c.chat.endsWith('@chatroom') || c.last?.is_group) && (
								<span className="shrink-0 rounded bg-base-100 px-1 text-[10px] text-base-500 dark:bg-base-800">群</span>
							)}
							<span className="ml-auto shrink-0 text-[11px] text-base-400">{clock(c.last?.ts)}</span>
						</div>
						<div className="truncate text-xs text-base-500">{lastLine(c)}</div>
						<div className="flex flex-wrap gap-1 empty:hidden">
							{c.send_mode === 'auto' ? (
								<span className="rounded bg-emerald-100 px-1.5 text-[11px] text-emerald-800 dark:bg-emerald-950 dark:text-emerald-300">
									agent 接管
								</span>
							) : c.send_mode === 'preview' ? (
								<span className="rounded bg-base-100 px-1.5 text-[11px] text-base-600 dark:bg-base-850 dark:text-base-300">要审批</span>
							) : null}
							{c.pending && (
								<span className="rounded bg-amber-100 px-1.5 text-[11px] text-amber-800 dark:bg-amber-950 dark:text-amber-300">
									等你决定
								</span>
							)}
							{!!c.previews?.length && (
								<span className="rounded bg-blue-100 px-1.5 text-[11px] text-blue-800 dark:bg-blue-950 dark:text-blue-300">
									{c.previews.length} 条{c.preview_only ? '草稿' : '待审批'}
								</span>
							)}
							{remaining && (
								<span className="rounded bg-amber-100 px-1.5 text-[11px] tabular-nums text-amber-800 dark:bg-amber-950 dark:text-amber-300">
									接管 · {remaining}
								</span>
							)}
							{c.busy && (
								<span className="rounded bg-violet-100 px-1.5 text-[11px] text-violet-800 dark:bg-violet-950 dark:text-violet-300">
									agent 思考中
								</span>
							)}
							<span className="text-[11px] text-base-400">{c.channel}</span>
						</div>
					</button>
				);
			})}
		</div>
	);
}

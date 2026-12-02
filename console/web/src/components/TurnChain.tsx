// Full decision chain of one agent turn, rendered from the bridge's per-stage Markdown.
import { useEffect, useState } from 'react';
import { marked } from 'marked';
import DOMPurify from 'dompurify';
import { twin, clock } from '../lib/twin';
import { errText } from './ui';

// Stages that are long and rarely needed start collapsed.
const COLLAPSED = new Set(['decide_request', 'express_request', 'scene', 'decide_response', 'express_response']);
const render = (md: string) => DOMPurify.sanitize(marked.parse(md || '', { async: false }) as string);

type Stage = { stage: string; ts: number; title: string; markdown: string };

export default function TurnChain({
	turnId,
	title = '',
	live = false,
	onClose
}: {
	turnId: string;
	title?: string;
	live?: boolean;
	onClose: () => void;
}) {
	const [stages, setStages] = useState<Stage[]>([]);
	const [error, setError] = useState('');
	const [loading, setLoading] = useState(true);
	const ended = stages.some((s) => s.stage === 'turn_end');

	useEffect(() => {
		let alive = true;
		let poll: ReturnType<typeof setTimeout>;
		const load = async () => {
			let got: Stage[] = [];
			try {
				got = (await twin.turn(turnId)).stages;
				if (alive) {
					setStages(got);
					setError('');
				}
			} catch (e) {
				if (alive) setError(errText(e));
			} finally {
				if (alive) setLoading(false);
			}
			if (alive && live && !got.some((s) => s.stage === 'turn_end')) poll = setTimeout(load, 1500);
		};
		load();
		return () => {
			alive = false;
			clearTimeout(poll);
		};
	}, [turnId, live]);

	return (
		<div className="fixed inset-0 z-[9998] flex justify-end bg-black/20" onClick={(e) => e.target === e.currentTarget && onClose()} role="presentation">
			<aside className="flex h-full w-full max-w-2xl flex-col bg-white shadow-2xl dark:bg-base-900" aria-label="决策链">
				<header className="flex items-center gap-2 border-b border-base-100 px-4 py-3 dark:border-base-850">
					<div className="min-w-0">
						<div className="text-sm font-medium">
							决策链 {title ? `· ${title}` : ''}
							{live && !ended && <span className="ml-1 animate-pulse text-xs text-violet-500">● 进行中，实时更新</span>}
						</div>
						<div className="truncate text-xs text-base-400">{turnId}</div>
					</div>
					<button className="ml-auto rounded-lg px-2 py-1 text-sm text-base-500 hover:bg-base-100 dark:hover:bg-base-850" onClick={onClose}>
						关闭
					</button>
				</header>
				<div className="flex-1 space-y-2 overflow-y-auto px-4 py-3">
					{loading ? (
						<div className="text-sm text-base-400">读取中…</div>
					) : error ? (
						<div className="text-sm text-red-500">{error}</div>
					) : !stages.length ? (
						<div className="text-sm text-base-400">这一轮没有留下决策记录。</div>
					) : (
						stages.map((s, i) => (
							<details key={i} className="rounded-xl border border-base-100 dark:border-base-850" open={!COLLAPSED.has(s.stage)}>
								<summary className="flex cursor-pointer items-center gap-2 px-3 py-2 text-sm">
									<span className="font-medium">{s.title}</span>
									<span className="text-xs text-base-400">{s.stage}</span>
									<span className="ml-auto text-xs tabular-nums text-base-400">{clock(s.ts)}</span>
								</summary>
								<div
									className="twin-md max-w-none overflow-x-auto border-t border-base-100 px-3 py-2 text-xs dark:border-base-850"
									dangerouslySetInnerHTML={{ __html: render(s.markdown) }}
								/>
							</details>
						))
					)}
				</div>
			</aside>
		</div>
	);
}

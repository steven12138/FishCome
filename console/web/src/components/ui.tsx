// Small shared pieces, styled like the Open WebUI ones the console used to borrow.
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

export function Tooltip({ content, children, className = 'flex' }: { content: ReactNode; children: ReactNode; className?: string }) {
	const ref = useRef<HTMLDivElement>(null);
	const [pos, setPos] = useState<{ x: number; y: number } | null>(null);
	const show = () => {
		const r = ref.current?.getBoundingClientRect();
		if (r) setPos({ x: r.left + r.width / 2, y: r.bottom + 6 });
	};
	return (
		<div ref={ref} className={className} onMouseEnter={show} onMouseLeave={() => setPos(null)} onFocus={show} onBlur={() => setPos(null)}>
			{children}
			{pos &&
				content &&
				createPortal(
					<div
						className="pointer-events-none fixed z-[99999999] max-w-xs -translate-x-1/2 rounded-lg border border-base-900 bg-base-950 px-2 py-1 text-xs text-white shadow-xl"
						style={{ left: Math.max(8, Math.min(window.innerWidth - 8, pos.x)), top: pos.y }}
					>
						{content}
					</div>,
					document.body
				)}
		</div>
	);
}

export function ConfirmDialog({
	show,
	title,
	message,
	confirmLabel = '确认',
	cancelLabel = '取消',
	onConfirm,
	onClose
}: {
	show: boolean;
	title: string;
	message: string;
	confirmLabel?: string;
	cancelLabel?: string;
	onConfirm: () => void;
	onClose: () => void;
}) {
	useEffect(() => {
		if (!show) return;
		const key = (e: KeyboardEvent) => {
			if (e.key === 'Escape') onClose();
			if (e.key === 'Enter') {
				onConfirm();
				onClose();
			}
		};
		window.addEventListener('keydown', key);
		return () => window.removeEventListener('keydown', key);
	}, [show, onConfirm, onClose]);
	if (!show) return null;
	return createPortal(
		<div
			className="fixed inset-0 z-[99999999] flex h-screen max-h-[100dvh] w-full justify-center overflow-hidden overscroll-contain bg-base-1000/60"
			onMouseDown={onClose}
		>
			<div
				role="dialog"
				aria-modal="true"
				aria-label={title}
				className="m-auto mx-2 max-h-[100dvh] w-[32rem] max-w-full rounded-3xl border border-base-0 bg-base-0 shadow-2xl dark:border-base-900 dark:bg-base-950"
				onMouseDown={(e) => e.stopPropagation()}
			>
				<div className="flex flex-col px-5 py-5">
					<div className="mb-2.5 text-sm font-medium dark:text-base-200">{title}</div>
					<div className="flex-1 text-sm text-base-500">{message}</div>
					<div className="mt-5 flex justify-between gap-1.5">
						<button
							type="button"
							className="flex h-7 w-full items-center justify-center gap-1.5 rounded-lg bg-base-100 px-2.5 text-xs font-normal text-base-800 transition hover:bg-base-100/70 dark:bg-base-850 dark:text-base-0 dark:hover:bg-base-850/60"
							onClick={onClose}
						>
							{cancelLabel}
						</button>
						<button
							type="button"
							className="flex h-7 w-full items-center justify-center gap-1.5 rounded-lg bg-base-900 px-2.5 text-xs font-normal text-base-0 transition hover:bg-base-1000 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
							onClick={() => {
								onConfirm();
								onClose();
							}}
						>
							{confirmLabel}
						</button>
					</div>
				</div>
			</div>
		</div>,
		document.body
	);
}

/** Re-render every `ms` (for countdowns and "x minutes ago"). */
export function useNow(ms = 1000): number {
	const [now, setNow] = useState(() => Date.now() / 1000);
	useEffect(() => {
		const t = setInterval(() => setNow(Date.now() / 1000), ms);
		return () => clearInterval(t);
	}, [ms]);
	return now;
}

/** Run `fn` now and every `ms` while mounted. */
export function useInterval(fn: () => void, ms: number, deps: unknown[] = []) {
	const saved = useRef(fn);
	saved.current = fn;
	useEffect(() => {
		saved.current();
		const t = setInterval(() => saved.current(), ms);
		return () => clearInterval(t);
		// eslint-disable-next-line react-hooks/exhaustive-deps
	}, [ms, ...deps]);
}

export const errText = (e: unknown) => (e instanceof Error ? e.message : String(e));

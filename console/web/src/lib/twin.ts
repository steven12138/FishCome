// Twin console: client for the Twin bridge (`twin api`), reached through this console's own server
// (same origin, /api proxied), plus the shared polling state every view reads.
import { useSyncExternalStore } from 'react';

export type TwinGemFile = { value: string; path: string; exists: boolean; mb: number };
export type TwinGem = {
	ok: boolean;
	error?: string;
	enabled: boolean;
	version: string;
	base_url: string;
	model: TwinGemFile;
	mmproj: TwinGemFile;
	found: { value: string; mb: number; mmproj: string }[];
	stickers: { named: number; files: number };
	pid: number | null;
	ready: boolean;
	managed: boolean;
	started: number;
	log: string[];
};
export type TwinGemTry = {
	lines: string[];
	gaps: (number | null)[];
	stickers: Record<string, string>;
	raw: string;
	skip: boolean;
	mode: string;
	seconds: number;
	usage: { prompt_tokens?: number; completion_tokens?: number; cached_tokens?: number };
	dropped: string[];
	prompt: { role: string; content: string }[];
};

export type TwinMessage = {
	channel: string;
	chat_id: string;
	msg_id: string;
	sender_id: string;
	sender_name: string;
	text: string;
	ts: number;
	outgoing: boolean;
	by_agent: boolean;
	is_group: boolean;
	mentions_me: boolean;
	reply_to_me: boolean;
	kind: string;
	chat_title: string;
	quote?: string;
	media?: string;
};

export type TwinPending = {
	id: string;
	channel: string;
	chat: string;
	title: string;
	sender: string;
	messages: { id: string; text: string; ts: number; kind: string }[];
	text: string;
	ts: number;
	created_at: number;
	remaining: number;
};

export type TwinChat = {
	preview_only?: boolean;
	channel: string;
	chat: string;
	title: string;
	last: TwinMessage | null;
	muted_until: number | null;
	owner_paused_until?: number | null;
	takeover_until?: number | null;
	takeover_seconds?: number;
	busy: boolean;
	active_turn?: string | null;
	previews: TwinMessage[];
	pending: TwinPending | null;
	impression: string;
	engaged_until?: number | null;
	send_mode?: 'auto' | 'preview' | null;
	preview?: boolean;
};

export type TwinInbox = {
	preview_only?: boolean;
	chats: TwinChat[];
	takeover: {
		hold_seconds: number;
		watched: boolean;
		pending: TwinPending[];
		history: { id: string; channel: string; chat: string; title: string; action: string; by: string; ts: number; messages: number }[];
	} | null;
	dry_run: boolean;
	time: number;
	errors?: TwinError[];
	channels?: { name: string; ready?: boolean; error?: string }[];
	paused_for?: number;
	setup_needed?: boolean;
	alerts?: { id: number; ts: number; channel: string; chat: string; title: string; reason: string; urgency: string; turn_id: string }[];
	doing?: { activity?: string; note?: string; until?: string };
};

export type TwinError = {
	ts: number;
	channel: string;
	chat: string;
	turn_id: string;
	type: string;
	message: string;
};

export type TwinTurn = {
	ts: number;
	focus: string;
	action: string;
	outcome: string;
	strength: number | null;
	tone: string;
	cue: string;
	turn_id: string;
};

export type TwinChatDetail = {
	messages: TwinMessage[];
	previews: TwinMessage[];
	turns: TwinTurn[];
	group_policy?: 'conversation' | null;
	short_term?: { summary: string; recent: TwinMessage[] };
	group_contexts?: { turn_id: string; ts: number; topic: string; audience: string; reason: string; action: string; message_count: number }[];
	relevance: {
		msg_id: string;
		ts: number;
		score: number;
		wake: boolean;
		mode: string;
		reasons: string[];
		features: Record<string, unknown>;
	}[];
	impression: { text: string; ts: number; samples: number } | null;
	muted_until: number | null;
	owner_paused_until?: number | null;
	takeover_until?: number | null;
	takeover_seconds?: number;
};

export const twinBase = (): string => {
	// Same origin: the console server proxies /api to the bridge. localStorage.twinApi overrides.
	try {
		const custom = localStorage.getItem('twinApi');
		if (custom) return custom.replace(/\/$/, '');
	} catch {
		/* storage may be blocked */
	}
	return '';
};

/** URL of a decoded picture the bridge serves from data/media, or '' if it has none. */
export const twinMedia = (path?: string): string => {
	const name = (path ?? '').split('/').pop() ?? '';
	return /^(?:[0-9a-f]{32}(?:_t|_v)?(?:_w)?\.jpg|generated_[0-9a-f]{32}\.png)$/.test(name)
		? `${twinBase()}/api/media/${name}` : '';
};

async function call<T>(path: string, body?: unknown): Promise<T> {
	const response = await fetch(`${twinBase()}${path}`, {
		method: body === undefined ? 'GET' : 'POST',
		headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
		body: body === undefined ? undefined : JSON.stringify(body)
	});
	let data: any = null;
	try {
		data = await response.json();
	} catch {
		/* non-JSON error page */
	}
	if (!response.ok || (data && data.ok === false)) {
		throw new Error(data?.error ?? data?.detail ?? `${response.status} ${response.statusText}`);
	}
	return data as T;
}

export type Key = { channel: string; chat: string };
export type TwinBlocked = { channel: string; chat: string; title: string; ts: number };

type TwinUsageRow = {
	provider: string;
	model: string;
	calls: number;
	prompt: number;
	completion: number;
	hit: number;
	miss: number;
	quiet: number;
	usd: number | null;
};

export const twin = {
	inbox: () => call<TwinInbox>('/api/inbox'),
	status: () => call<any>('/api/status'),
	usage: (days = 1) =>
		call<{ since: number; days: number; providers: TwinUsageRow[] }>(`/api/usage?days=${days}`),
	chat: (k: Key, limit = 80) =>
		call<TwinChatDetail>(
			`/api/chat?channel=${encodeURIComponent(k.channel)}&chat=${encodeURIComponent(k.chat)}&limit=${limit}`
		),
	turn: (id: string) => call<{ turn_id: string; stages: any[]; text: string }>(`/api/turn?id=${encodeURIComponent(id)}`),
	decide: (id: string, action: 'takeover' | 'agent' | 'ignore') =>
		call('/api/takeover/decide', { id, action }),
	takeover: (k: Key, minutes?: number) => call('/api/takeover', { ...k, minutes }),
	takeoverClock: (k: Key, seconds: number) => call('/api/takeover/clock', { ...k, seconds }),
	resume: (k: Key) => call('/api/resume', k),
	syncHistory: (k: Key) =>
		call<{ loaded: number; added: number; oldest: number | null }>('/api/sync_history', k),
	reply: (k: Key, text: string) => call<{ message: TwinMessage }>('/api/reply', { ...k, text }),
	sendPreview: (k: Key, id: string, text?: string) =>
		call<{ message: TwinMessage }>('/api/preview/send', { ...k, id, text }),
	discardPreview: (k: Key, id?: string) => call('/api/preview/discard', { ...k, id }),
	remember: (k: Key) => call<{ impression: string }>('/api/remember', k),
	wake: (k: Key) => call<{ message: TwinMessage }>('/api/wake', k),
	blacklist: () => call<{ chats: TwinBlocked[] }>('/api/blacklist'),
	setBlocked: (k: Key, blocked: boolean, title?: string) =>
		call<{ moved: number; chats: TwinBlocked[] }>('/api/blacklist', { ...k, blocked, title }),
	life: () => call<any>('/api/life'),
	timeline: (since = 0) => call<{ seq: number; events: any[] }>(`/api/brain/timeline?since=${since}&limit=400`),
	focusState: () => call<any>('/api/focus/state'),
	stream: () => call<any>('/api/stream'),
	memes: () => call<any>('/api/memes'),
	setMemeNote: (id: number, note: string) => call('/api/memes', { id, note }),
	deleteMeme: (id: number) => call('/api/memes', { id, delete: true }),
	renoteMeme: (id: number) => call<{ note: string; note_by: string }>('/api/memes', { id, renote: true }),
	memeImage: (path: string) => `${twinBase()}${path}`,
	ackAlert: (id?: number) => call('/api/alerts/ack', id === undefined ? {} : { id }),
	engage: (k: Key, minutes: number) =>
		call<{ engaged_until: number | null }>('/api/engage', { ...k, minutes }),
	setSendMode: (k: Key, mode: 'auto' | 'preview' | 'default') =>
		call<{ send_mode: string | null; preview: boolean }>('/api/send_mode', { ...k, mode }),
	setDryRun: (dry_run: boolean) => call<{ dry_run: boolean }>('/api/dry_run', { dry_run }),
	settings: () => call<TwinSettings>('/api/settings'),
	memory: () => call<TwinMemory>('/api/memory_blocks'),
	saveMemoryBlock: (scope: string, items: string[], label?: string) =>
		call<{ items: string[] }>('/api/memory_blocks', { scope, items, ...(label ? { label } : {}) }),
	tidyMemory: () => call<{ started: boolean; note?: string }>('/api/memory_tidy', {}),
	providers: () => call<{ providers: TwinProvider[]; used: Record<string, string>; fallback: string[] }>('/api/llm/providers'),
	saveProviders: (providers: Record<string, unknown>[]) => call('/api/llm/providers', { providers }),
	testProvider: (body: { name?: string; base_url?: string; api_key?: string }) =>
		call<{ models: string[]; note?: string }>('/api/llm/providers/test', body),
	pingModel: (value: string) =>
		call<{ answered: boolean; reply?: string; error?: string; ms?: number }>('/api/llm/ping', { value }),
	wechat: () => call<TwinWeChat>('/api/wechat/sandbox'),
	wechatAction: (body: { action?: string; config?: Record<string, unknown> }) =>
		call<TwinWeChat>('/api/wechat/sandbox', body),
	telegram: () => call<TwinTelegram>('/api/telegram'),
	telegramAction: (body: { action: string; [key: string]: unknown }) => call<TwinTelegram>('/api/telegram', body),
	initiative: () => call<TwinInitiative>('/api/initiative'),
	setInitiative: (body: {
		mode?: TwinInitiative['mode'];
		chat?: string;
		allowed?: boolean;
		interests?: string[];
	}) => call<TwinInitiative>('/api/initiative', body),
	summarizeInterests: (body: { chat?: string; all?: boolean }) =>
		call<{ interests?: string[]; started?: number }>('/api/initiative/summarize', body),
	gem: () => call<TwinGem>('/api/gem'),
	gemTry: (channel: string, chat: string, meaning: string) =>
		call<TwinGemTry>('/api/gem', { action: 'try', channel, chat, meaning }),
	gemRestart: () => call<{ result: string }>('/api/gem', { action: 'restart' }),
	saveSettings: (settings: Record<string, Record<string, unknown>>) =>
		call<TwinSettings & { changed: string[]; restart: string[] }>('/api/settings', { settings })
};

export type TwinField = {
	key: string;
	kind: 'bool' | 'int' | 'float' | 'str' | 'text' | 'lines' | 'select' | 'model';
	label: string;
	help: string;
	value: any;
	restart: boolean;
	options?: string[];
	option_labels?: Record<string, string>;
	option_ready?: Record<string, boolean>;
	implicit?: boolean;
	min?: number;
	max?: number;
};

export type TwinProvider = {
	name: string;
	base_url: string;
	models: string[];
	has_key: boolean;
	key_tail: string;
	builtin?: boolean;
	label?: string;
	kind?: 'api' | 'login' | 'cli' | 'openai';
	hint?: string;
	ready?: boolean;
	note?: string;
	key_source?: '' | 'env' | 'console';
	key_env?: string;
};

export type TwinWeChat = {
	sandbox: {
		name: string;
		instance: string;
		running: boolean;
		logged_in: boolean;
		account: string | null;
		keys: { missing?: string[] | null };
		display: string | null;
		x_display: string | null;
		launcher: string | null;
		vnc_port: number;
		novnc_port: number;
		screen_notes: string[];
	};
	login: { status: string; has_qr?: boolean; button?: string; source?: string; error?: string };
	config: { display: string; launcher: string; screen: string; vnc_port: number; novnc_port: number; vnc_listen: string };
	container: boolean;
	can_virtual: boolean;
	can_vnc: boolean;
	can_novnc: boolean;
	novnc_public: string;
};

export type TwinTelegram = {
	keys: boolean;
	keys_source: '' | 'env' | 'console';
	api_id: string;
	authorized: boolean | null;
	account: string;
	step: '' | 'code' | 'password';
	phone: string;
	error: string;
	enabled: boolean;
	reply_chats: string[];
	news_channels: string[];
	channel: { running: boolean; ready: boolean; error: string; chats: { chat: string; title: string }[] };
	news: { running: boolean; ready: boolean; following: string[]; error: string };
	dry_run: boolean;
};

export type TwinInitiativeChat = {
	chat: string;
	title: string;
	group: boolean;
	last: number | null;
	agent_lines: number;
	listed: boolean;
	auto: boolean;
	auto_why: string;
	allowed: boolean;
	muted: boolean;
	owner: boolean;
	interests: string[];
	interests_by: string;
	interests_updated: number | null;
};

export type TwinInitiative = {
	mode: 'auto' | 'list' | 'off';
	chats: TwinInitiativeChat[];
	listed_unknown: string[];
	per_day: number;
	sent_today: number;
	log: { ts: number; reason: string; outcome: string; to?: string }[];
};

export type TwinMemoryBlock = {
	scope: string;
	label: string;
	name: string;
	items: string[];
	updated: number;
	by: string;
};

export type TwinMemory = {
	blocks: TwinMemoryBlock[];
	consolidated: { chat: string; name: string; through: number }[];
	tidy_minutes: number;
	tidying: boolean;
	last_tidy: number | null;
	embeddings: { enabled: boolean; model: string; ready: boolean; failed: string; vectors: Record<string, number> };
};

export type TwinModelRow = {
	role: string;
	models: string[];
	note?: string;
	keys?: string[];
};

export type TwinSettings = {
	sections: { id: string; title: string; help: string; wide: boolean; fields: TwinField[]; page: string; target: string }[];
	pages: { id: string; title: string }[];
	secrets: { llm: boolean | null };
	problems?: string[];
	models?: TwinModelRow[];
	chains?: Record<string, TwinChainState[]>;
};

// How one model in a running fallback chain is doing (settings.chain_state).
export type TwinChainState = {
	name: string;
	cooling: number;
	error: string;
	error_ago: number | null;
	ok_ago: number | null;
	last: boolean;
};


// -- shared polling state ------------------------------------------------------
// One poller for the whole app: the takeover prompt and every tab read this state. Polling
// /api/inbox also tells the bridge that someone is watching, which makes it hold new messages.

type State = { inbox: TwinInbox | null; error: string; online: boolean; selected: Key | null; tab: string };
const TAB_IDS = ['chats', 'loop', 'life', 'memory', 'memes', 'initiative', 'wechat', 'telegram', 'status', 'settings'];
const hashTab = () => {
	const hash = typeof location !== 'undefined' ? location.hash.replace('#', '') : '';
	return TAB_IDS.includes(hash) ? hash : 'chats';
};
let state: State = { inbox: null, error: '', online: false, selected: null, tab: hashTab() };
const subscribers = new Set<() => void>();
const setState = (patch: Partial<State>) => {
	state = { ...state, ...patch };
	subscribers.forEach((fn) => fn());
};
const subscribe = (fn: () => void) => {
	subscribers.add(fn);
	return () => subscribers.delete(fn);
};
export function useTwin<T>(select: (s: State) => T): T {
	return useSyncExternalStore(subscribe, () => select(state));
}
export const setSelected = (selected: Key | null) => setState({ selected });
export const setTab = (tab: string) => {
	setState({ tab });
	history.replaceState(null, '', `#${tab}`);
};
export const getState = () => state;

// Selectors must return the same object for the same state (useSyncExternalStore): no fresh [] here.
const NO_PENDING: TwinPending[] = [];
export const pendingOf = (inbox: TwinInbox | null) => inbox?.takeover?.pending ?? NO_PENDING;
export const previewCountOf = (inbox: TwinInbox | null) =>
	inbox?.chats.reduce((n, c) => n + (c.previews?.length ?? 0), 0) ?? 0;

const seenPending = new Set<string>();
const seenPreviews = new Set<string>();
let timer: ReturnType<typeof setTimeout> | null = null;
let users = 0;
let primed = false;
const listeners = new Set<(event: TwinEvent) => void>();

export type TwinEvent =
	| { type: 'alert'; alert: { id: number; title: string; reason: string; urgency: string } }
	| { type: 'pending'; pending: TwinPending }
	| { type: 'preview'; chat: TwinChat; preview: TwinMessage };

export const onTwinEvent = (fn: (event: TwinEvent) => void) => {
	listeners.add(fn);
	return () => {
		listeners.delete(fn);
	};
};

const emit = (event: TwinEvent) => listeners.forEach((fn) => fn(event));

export async function refreshTwin(): Promise<void> {
	try {
		const data = await twin.inbox();
		setState({ inbox: data, online: true, error: '' });
		for (const alert of data.alerts ?? []) {
			const id = `alert:${alert.id}`;
			if (!seenPending.has(id)) {
				seenPending.add(id);
				if (primed) emit({ type: 'alert', alert });
			}
		}
		for (const pending of data.takeover?.pending ?? []) {
			if (!seenPending.has(pending.id)) {
				seenPending.add(pending.id);
				if (primed) emit({ type: 'pending', pending });
			}
		}
		for (const chat of data.chats) {
			for (const preview of chat.previews ?? []) {
				const id = `${chat.channel}:${chat.chat}:${preview.msg_id}`;
				if (!seenPreviews.has(id)) {
					seenPreviews.add(id);
					if (primed) emit({ type: 'preview', chat, preview });
				}
			}
		}
		primed = true;
	} catch (error) {
		setState({ online: false, error: error instanceof Error ? error.message : String(error) });
	}
}

const loop = async () => {
	await refreshTwin();
	const fast = pendingOf(state.inbox).length > 0;
	const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden';
	// Keep polling (slower) while hidden: a background tab can still raise notifications,
	// and the bridge only holds messages while someone watches.
	timer = setTimeout(loop, fast ? 1000 : hidden ? 5000 : 2000);
};

/** Start the shared poller; returns a stop function (ref-counted). */
export function startPolling(): () => void {
	users += 1;
	if (users === 1) loop();
	return () => {
		users -= 1;
		if (users === 0 && timer) {
			clearTimeout(timer);
			timer = null;
		}
	};
}

// -- formatting helpers ----------------------------------------------------------

export const clock = (ts: number | null | undefined): string => {
	if (!ts) return '';
	const date = new Date(ts * 1000);
	const now = new Date();
	const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
	if (date.toDateString() === now.toDateString()) return time;
	return `${date.getMonth() + 1}/${date.getDate()} ${time}`;
};

export const until = (ts: number | null | undefined, now = Date.now() / 1000): string => {
	if (!ts || ts <= now) return '';
	const minutes = Math.ceil((ts - now) / 60);
	return minutes >= 60 ? `${Math.floor(minutes / 60)}小时${minutes % 60}分` : `${minutes}分钟`;
};

export const takeoverRemaining = (ts: number | null | undefined, now = Date.now() / 1000) => {
	const seconds = Math.ceil((ts ?? 0) - now);
	if (seconds <= 0) return '';
	const pad = (part: number) => String(part).padStart(2, '0');
	const minutes = Math.floor(seconds / 60);
	return minutes >= 60
		? `${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}:${pad(seconds % 60)}`
		: `${pad(minutes)}:${pad(seconds % 60)}`;
};

export const ACTION_LABELS: Record<string, string> = {
	listen: '只听',
	wait: '等等再看',
	ack: '回应',
	answer: '回答',
	clarify: '追问',
	support: '接话',
	research: '查资料',
	draw: '画梗图',
	draw_unavailable: '暂时画不了',
	takeover: '我来接管',
	agent: '交给 agent',
	ignore: '忽略',
	handled: '本人已回复'
};

export const OUTCOME_LABELS: Record<string, string> = {
	silent: '没说话',
	deferred: '延后',
	preview: '生成预览',
	sent: '已发送',
	interrupted: '被打断',
	draft: '微信有草稿',
	editor: '输入框暂不可用',
	foreground: '微信在前台',
	unconfirmed: '发送未确认',
	error: '出错'
};

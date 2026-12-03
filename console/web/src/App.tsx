// Twin takeover console: every chat the agent may answer, what it is doing, why (full decision
// chain per turn), and the owner's controls.
import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { twin, twinBase, refreshTwin, startPolling, setSelected, setTab as storeTab, useTwin, clock } from './lib/twin';
import { ConfirmDialog, Tooltip, errText } from './components/ui';
import ChatList from './components/ChatList';
import ChatPanel from './components/ChatPanel';
import StatusPanel from './components/StatusPanel';
import SettingsPanel from './components/SettingsPanel';
import LifePanel from './components/LifePanel';
import LoopPanel from './components/LoopPanel';
import MemoryPanel from './components/MemoryPanel';
import MemesPanel from './components/MemesPanel';
import InitiativePanel from './components/InitiativePanel';
import WeChatPanel from './components/WeChatPanel';
import TelegramPanel from './components/TelegramPanel';
import SetupWizard from './components/SetupWizard';
import TakeoverPrompt from './components/TakeoverPrompt';

type Tab = 'chats' | 'loop' | 'life' | 'memory' | 'memes' | 'initiative' | 'wechat' | 'telegram' | 'status' | 'settings';
const TABS: [Tab, string][] = [
	['chats', '会话'],
	['loop', '主循环'],
	['life', '日常'],
	['memory', '记忆'],
	['memes', '表情'],
	['initiative', '主动'],
	['wechat', '微信'],
	['telegram', 'Telegram'],
	['status', '状态'],
	['settings', '设置']
];


function useMobile() {
	const [mobile, setMobile] = useState(() => window.innerWidth < 768);
	useEffect(() => {
		const on = () => setMobile(window.innerWidth < 768);
		window.addEventListener('resize', on);
		return () => window.removeEventListener('resize', on);
	}, []);
	return mobile;
}

export default function App() {
	const inbox = useTwin((s) => s.inbox);
	const online = useTwin((s) => s.online);
	const error = useTwin((s) => s.error);
	const selected = useTwin((s) => s.selected);
	const mobile = useMobile();
	const tab = useTwin((s) => s.tab) as Tab;
	const [confirmLive, setConfirmLive] = useState(false);
	const [setupLater, setSetupLater] = useState(() => sessionStorage.getItem('twinSetupLater') === '1');
	const channelErrors = useRef(new Map<string, string>());
	const [notifyPermission, setNotifyPermission] = useState<string>(
		typeof Notification !== 'undefined' ? Notification.permission : 'unsupported'
	);

	const setTab = (t: Tab) => storeTab(t);

	useEffect(() => startPolling(), []);
	useEffect(() => {
		for (const channel of inbox?.channels ?? []) {
			const error = channel.error || '';
			if (error && channelErrors.current.get(channel.name) !== error) {
				toast.error(`${channel.name === 'wechat' ? '微信' : channel.name}连接失败：${error}`, { duration: 12000 });
			}
			channelErrors.current.set(channel.name, error);
		}
	}, [inbox?.channels]);

	const chats = inbox?.chats ?? [];
	const current = selected ? chats.find((c) => c.channel === selected.channel && c.chat === selected.chat) ?? null : null;
	// Pick the first chat that needs attention, else the most recent one.
	useEffect(() => {
		if (selected || !chats.length || mobile) return;
		const first =
			chats.find((c) => c.pending) ??
			chats.find((c) => c.previews?.length) ??
			[...chats].sort((a, b) => (b.last?.ts ?? 0) - (a.last?.ts ?? 0))[0];
		setSelected({ channel: first.channel, chat: first.chat });
	}, [selected, chats, mobile]);

	const setDryRun = async (value: boolean) => {
		try {
			await twin.setDryRun(value);
			toast.success(value ? '已切回预览模式：agent 只生成预览，不会发送' : '已开启自动发送');
		} catch (e) {
			toast.error(errText(e));
		}
		refreshTwin();
	};

	const askNotify = async () => {
		if (typeof Notification === 'undefined') return;
		setNotifyPermission(await Notification.requestPermission());
	};

	const where = twinBase() || location.origin;

	return (
		<div className="flex h-screen max-h-[100dvh] w-full max-w-full flex-col">
			<TakeoverPrompt />
			{inbox?.setup_needed && !setupLater && (
				<SetupWizard
					onClose={() => {
						sessionStorage.setItem('twinSetupLater', '1');
						setSetupLater(true);
					}}
				/>
			)}
			<ConfirmDialog
				show={confirmLive}
				title="开启自动发送？"
				message="关闭预览模式后，agent 会直接用账号给参与的会话发消息，不再等你审批。随时可以在这里切回预览。"
				confirmLabel="开启自动发送"
				onConfirm={() => setDryRun(false)}
				onClose={() => setConfirmLive(false)}
			/>

			<nav className="select-none border-b border-base-100 px-2.5 pb-1 pt-1.5 dark:border-base-850">
				<div className="flex items-center gap-1.5">
					<div className="flex items-center gap-1 overflow-x-auto text-sm">
						<span className="mr-2 hidden whitespace-nowrap font-medium sm:inline">Twin 接管台</span>
						{TABS.map(([id, label]) => (
							<button
								key={id}
								className={`whitespace-nowrap rounded-lg px-2 py-1 transition ${
									tab === id ? 'bg-base-100 dark:bg-base-850' : 'text-base-500 hover:text-base-800 dark:hover:text-base-200'
								}`}
								onClick={() => setTab(id)}
							>
								{label}
							</button>
						))}
					</div>

					<div className="ml-auto flex items-center gap-2 text-xs">
						{inbox?.setup_needed && setupLater && (
							<button
								className="whitespace-nowrap rounded-lg bg-amber-100 px-2 py-1 text-amber-800 hover:bg-amber-200 dark:bg-amber-900/40 dark:text-amber-300"
								onClick={() => {
									sessionStorage.removeItem('twinSetupLater');
									setSetupLater(false);
								}}
							>
								继续设置
							</button>
						)}
						{notifyPermission === 'default' && (
							<button
								className="hidden whitespace-nowrap rounded-lg px-2 py-1 text-base-500 hover:bg-base-100 sm:inline-block dark:hover:bg-base-850"
								onClick={askNotify}
							>
								开启桌面通知
							</button>
						)}
						{inbox &&
							(inbox.preview_only ? (
								<span className="whitespace-nowrap text-base-500">桌面通知 · 仅预览</span>
							) : inbox.dry_run ? (
								<Tooltip content="agent 只生成预览，你批准后才发送。点击开启自动发送">
									<button
										className="whitespace-nowrap rounded-full bg-emerald-50 px-2.5 py-1 text-emerald-700 hover:bg-emerald-100 dark:bg-emerald-950 dark:text-emerald-300"
										onClick={() => setConfirmLive(true)}
									>
										预览模式
									</button>
								</Tooltip>
							) : (
								<Tooltip content="agent 会直接发送。点击切回预览模式">
									<button
										className="whitespace-nowrap rounded-full bg-red-50 px-2.5 py-1 text-red-700 hover:bg-red-100 dark:bg-red-950 dark:text-red-300"
										onClick={() => setDryRun(true)}
									>
										自动发送中
									</button>
								</Tooltip>
							))}
						<Tooltip content={online ? `已连接 ${where}` : `连不上 ${where}：${error}`}>
							<span className="flex items-center gap-1 text-base-500">
								<span className={`size-2 rounded-full ${online ? 'bg-emerald-500' : 'bg-red-500'}`}></span>
								<span className="hidden sm:inline">{online ? '在线' : '离线'}</span>
							</span>
						</Tooltip>
					</div>
				</div>
			</nav>

			{!!inbox?.alerts?.length && (
				<div className="border-b border-red-200 bg-red-50 px-4 py-2 text-xs text-red-800 dark:border-red-900 dark:bg-red-950/60 dark:text-red-200">
					{inbox.alerts.map((a) => (
						<div key={a.id} className="flex items-center gap-2 py-0.5">
							<span className="font-medium">
								{a.urgency === 'high' ? '⚠ 急：' : '需要你：'}
								{a.title}
							</span>
							<span className="truncate">{a.reason}</span>
							<button
								className="ml-auto shrink-0 underline"
								onClick={() => {
									setSelected({ channel: a.channel, chat: a.chat });
									setTab('chats');
								}}
							>
								去看
							</button>
							<button className="shrink-0 underline" onClick={() => twin.ackAlert(a.id).then(refreshTwin)}>
								知道了
							</button>
						</div>
					))}
				</div>
			)}

			{inbox?.paused_for ? (
				<div className="border-b border-amber-100 bg-amber-50 px-4 py-1.5 text-xs text-amber-800 dark:border-amber-950 dark:bg-amber-950/50 dark:text-amber-300">
					你在用微信（微信在前台），agent 暂停看消息，切走后约 {inbox.paused_for} 秒恢复；排队的消息不会丢。
				</div>
			) : inbox?.doing?.activity ? (
				<div className="border-b border-base-100 px-4 py-1 text-[11px] text-base-500 dark:border-base-850">
					agent 现在：{inbox.doing.activity}
					{inbox.doing.note ? ` · ${inbox.doing.note}` : ''}（到 {inbox.doing.until}）
				</div>
			) : null}

			{!!inbox?.errors?.length && (
				<div className="flex items-center gap-2 border-b border-red-100 bg-red-50 px-4 py-1.5 text-xs text-red-700 dark:border-red-950 dark:bg-red-950/50 dark:text-red-300">
					<span className="shrink-0 whitespace-nowrap font-medium">agent 最近出错</span>
					<span className="truncate">
						{clock(inbox.errors[0].ts)} · {inbox.errors[0].chat} · {inbox.errors[0].type}: {inbox.errors[0].message}
					</span>
					<button className="ml-auto shrink-0 underline" onClick={() => setTab('status')}>
						详情
					</button>
				</div>
			)}

			{!online && !inbox ? (
				<div className="m-auto max-w-md p-6 text-center text-sm text-base-500">
					<div className="mb-2 text-base text-base-800 dark:text-base-200">连不上 Twin</div>
					<div>
						先启动桥（<code className="rounded bg-base-100 px-1 dark:bg-base-850">scripts/agent.sh start</code>
						），接管台通过 <code>{where}</code> 读取消息。
					</div>
					{error && <div className="mt-2 text-xs text-red-500">{error}</div>}
				</div>
			) : tab === 'chats' ? (
				<div className="flex min-h-0 flex-1">
					<div
						className={`shrink-0 overflow-y-auto border-r border-base-100 dark:border-base-850 ${
							mobile ? (current ? 'hidden' : 'w-full') : 'w-72'
						}`}
					>
						<ChatList chats={chats} selected={selected} onSelect={setSelected} />
					</div>
					<div className={`flex min-w-0 flex-1 flex-col ${mobile && !current ? 'hidden' : ''}`}>
						{current ? (
							<ChatPanel
								key={`${current.channel}:${current.chat}`}
								chat={current}
								dryRun={inbox?.dry_run ?? true}
								onBack={() => setSelected(null)}
							/>
						) : (
							<div className="m-auto text-sm text-base-500">{chats.length ? '选一个会话' : '还没有会话。去「设置」添加。'}</div>
						)}
					</div>
				</div>
			) : tab === 'loop' ? (
				<div className="min-h-0 flex-1">
					<LoopPanel />
				</div>
			) : (
				<div className="min-h-0 flex-1 overflow-y-auto">
					{tab === 'life' && <LifePanel />}
					{tab === 'memory' && <MemoryPanel />}
					{tab === 'memes' && <MemesPanel />}
					{tab === 'initiative' && <InitiativePanel />}
					{tab === 'wechat' && <WeChatPanel />}
					{tab === 'telegram' && <TelegramPanel />}
					{tab === 'status' && <StatusPanel inbox={inbox} />}
					{tab === 'settings' && <SettingsPanel />}
				</div>
			)}
		</div>
	);
}

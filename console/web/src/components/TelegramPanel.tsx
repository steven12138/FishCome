// Telegram without a terminal: the app keys from my.telegram.org, login (phone → code → 2FA password),
// auto-reply on/off, which chats it answers and which news channels it reads.
import { useRef, useState } from 'react';
import { toast } from 'sonner';
import { twin, setTab, type TwinTelegram } from '../lib/twin';
import { errText, useInterval } from './ui';

const inputCls = 'h-10 rounded-lg border border-base-200 bg-transparent px-3 dark:border-base-700';
const areaCls = 'min-h-24 rounded-lg border border-base-200 bg-transparent px-3 py-2 font-mono text-[13px] dark:border-base-700';
const card = 'rounded-2xl border border-base-100 p-5 dark:border-base-850';
const primary = 'h-10 rounded-lg bg-base-900 px-5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900';
const secondary = 'h-10 rounded-lg border border-base-200 px-4 hover:bg-base-50 disabled:opacity-40 dark:border-base-700 dark:hover:bg-base-850';
const danger =
	'h-10 rounded-lg border border-red-200 px-4 text-red-600 hover:bg-red-50 disabled:opacity-40 dark:border-red-900/60 dark:hover:bg-red-900/20';

function Step({ n, title, done, children }: { n: number; title: string; done: boolean; children: React.ReactNode }) {
	return (
		<section className={card}>
			<div className="mb-3 flex items-center gap-2">
				<span
					className={`flex h-6 w-6 items-center justify-center rounded-full text-xs ${done ? 'bg-emerald-500 text-white' : 'bg-base-100 dark:bg-base-850'}`}
				>
					{done ? '✓' : n}
				</span>
				<h3 className="text-base font-medium">{title}</h3>
			</div>
			{children}
		</section>
	);
}

export default function TelegramPanel() {
	const [data, setData] = useState<TwinTelegram | null>(null);
	const [error, setError] = useState('');
	const [busy, setBusy] = useState('');
	const [form, setForm] = useState({ api_id: '', api_hash: '', phone: '', code: '', password: '' });
	const [lists, setLists] = useState({ reply_chats: '', news_channels: '' });
	const first = useRef(true);

	useInterval(async () => {
		try {
			const fresh = await twin.telegram();
			if (first.current) {
				setLists({ reply_chats: fresh.reply_chats.join('\n'), news_channels: fresh.news_channels.join('\n') });
				first.current = false;
			}
			setData(fresh);
			setError('');
		} catch (e) {
			setError(errText(e));
		}
	}, 4000);

	const act = async (action: string, extra: Record<string, unknown> = {}, done = '') => {
		setBusy(action);
		try {
			setData(await twin.telegramAction({ action, ...extra }));
			if (done) toast.success(done);
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy('');
		}
	};

	const saveLists = async () => {
		setBusy('lists');
		try {
			const split = (text: string) => text.split('\n').map((s) => s.trim()).filter(Boolean);
			await twin.saveSettings({ telegram: { reply_chats: split(lists.reply_chats), news_channels: split(lists.news_channels) } });
			toast.success('保存了，几秒后生效');
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy('');
		}
	};

	if (!data) return <div className="mx-auto max-w-5xl p-4 text-sm text-base-400">{error || '读取中…'}</div>;
	const set = (k: keyof typeof form, v: string) => setForm((f) => ({ ...f, [k]: v }));
	const loggedIn = !!data.authorized;
	const statusText = !data.keys ? '还没填应用密钥' : loggedIn ? `已登录 ${data.account}` : data.step ? '登录中' : '还没登录';
	const channelText = !data.enabled
		? '关着'
		: data.channel.error
			? `出错：${data.channel.error}`
			: data.channel.ready
				? `在线，参与 ${data.channel.chats.length} 个聊天`
				: data.channel.running
					? '连接中…'
					: loggedIn
						? '没在运行'
						: '登录后开始';
	const newsText = !data.news_channels.length
		? '没填频道'
		: data.news.ready
			? `在看：${data.news.following.join('、')}`
			: data.news.error || (loggedIn ? '连接中…' : '登录后开始');

	return (
		<div className="mx-auto max-w-5xl space-y-3 p-4 text-sm">
			<section className={card}>
				<div className="flex flex-wrap items-center gap-3">
					<span
						className={`h-3 w-3 shrink-0 rounded-full ${loggedIn ? 'bg-emerald-500' : data.keys ? 'bg-amber-400' : 'bg-base-300 dark:bg-base-700'}`}
					></span>
					<h3 className="text-base font-medium">{statusText}</h3>
					{loggedIn && (
						<button
							className={`ml-auto ${danger}`}
							disabled={!!busy}
							onClick={() => confirm('退出这个 Telegram 账号？这台机器上的登录会话会被删掉，之后要重新登录。') && act('logout', {}, '已退出')}
						>
							退出登录
						</button>
					)}
				</div>
				<dl className="mt-3 grid grid-cols-[6rem_1fr] gap-y-1.5 text-[13px]">
					<dt className="text-base-400">自动回复</dt>
					<dd className={data.channel.error ? 'text-amber-600' : ''}>{channelText}</dd>
					<dt className="text-base-400">新闻频道</dt>
					<dd className={data.news.error && !data.news.ready ? 'text-amber-600' : ''}>{newsText}</dd>
					{data.error && (
						<>
							<dt className="text-base-400">提示</dt>
							<dd className="text-amber-600">{data.error}</dd>
						</>
					)}
				</dl>
				<div className="mt-3 text-xs text-base-400">
					agent 只有在登录后才会拿到 Telegram 相关的工具（看频道 read_news 等）；没接入时提示词里也不会提 Telegram。
				</div>
			</section>

			<Step n={1} title="应用密钥（api_id / api_hash）" done={data.keys}>
				{data.keys_source === 'env' ? (
					<div className="text-base-500">已写在 .env 或环境变量里（api_id {data.api_id}）。要换就改那里，然后重启。</div>
				) : (
					<>
						<ol className="mb-3 list-decimal space-y-1 pl-5 text-[13px] text-base-600 dark:text-base-300">
							<li>
								打开{' '}
								<a className="underline" href="https://my.telegram.org/apps" target="_blank" rel="noreferrer">
									my.telegram.org/apps
								</a>
								，用你自己的手机号登录（验证码发在 Telegram App 里，不是短信）。
							</li>
							<li>
								第一次进会让你创建应用：App title 和 Short name 随便填（比如 twin / twinagent），Platform 选 Desktop，URL 和
								Description 可以空着，提交。
							</li>
							<li>把页面上的 App api_id（一串数字）和 App api_hash（32 位）填到下面。</li>
						</ol>
						<div className="mb-3 rounded-lg bg-base-50 p-3 text-xs text-base-500 dark:bg-base-900">
							这对密钥代表“应用”，不是账号：agent 用哪个 Telegram 账号说话，由下一步登录的手机号决定，可以和创建应用的账号不是同一个。
							每个部署的人都应该用自己的密钥，别分享、别提交到 git，公开过的密钥会被 Telegram 停用。密钥保存在
							profile 的 data/telegram-app.json。
						</div>
						<div className="flex flex-wrap items-end gap-2">
							<label className="flex flex-col gap-1">
								<span className="text-xs text-base-500">api_id</span>
								<input className={`${inputCls} w-36`} inputMode="numeric" value={form.api_id} placeholder={data.api_id} onChange={(e) => set('api_id', e.currentTarget.value)} />
							</label>
							<label className="flex min-w-64 flex-1 flex-col gap-1">
								<span className="text-xs text-base-500">api_hash</span>
								<input className={`${inputCls} font-mono`} value={form.api_hash} onChange={(e) => set('api_hash', e.currentTarget.value)} autoComplete="off" />
							</label>
							<button
								className={primary}
								disabled={!!busy || !form.api_id || !form.api_hash}
								onClick={() => act('keys', { api_id: form.api_id, api_hash: form.api_hash }, '保存了')}
							>
								{data.keys ? '换一对' : '保存'}
							</button>
						</div>
						{data.keys && loggedIn && <div className="mt-2 text-xs text-base-400">换密钥后要重新登录。</div>}
					</>
				)}
			</Step>

			<Step n={2} title="登录账号" done={loggedIn}>
				{!data.keys ? (
					<div className="text-base-400">先填上一步的密钥。</div>
				) : loggedIn ? (
					<div className="text-base-500">已登录 {data.account}。agent 用这个账号收发消息（是普通用户账号，不是 bot）。</div>
				) : data.step === 'code' ? (
					<div className="flex flex-wrap items-end gap-2">
						<label className="flex flex-col gap-1">
							<span className="text-xs text-base-500">验证码（发到 {data.phone} 已登录的 Telegram App 里，没有再看短信）</span>
							<input className={`${inputCls} w-40`} inputMode="numeric" value={form.code} onChange={(e) => set('code', e.currentTarget.value)} autoFocus />
						</label>
						<button className={primary} disabled={!!busy || !form.code} onClick={() => act('code', { code: form.code })}>
							{busy === 'code' ? '登录中…' : '登录'}
						</button>
						<button className={secondary} disabled={!!busy} onClick={() => act('cancel')}>
							换号码
						</button>
					</div>
				) : data.step === 'password' ? (
					<div className="flex flex-wrap items-end gap-2">
						<label className="flex flex-col gap-1">
							<span className="text-xs text-base-500">这个账号开了两步验证，填密码</span>
							<input type="password" className={`${inputCls} w-56`} value={form.password} onChange={(e) => set('password', e.currentTarget.value)} autoFocus />
						</label>
						<button className={primary} disabled={!!busy || !form.password} onClick={() => act('password', { password: form.password })}>
							{busy === 'password' ? '登录中…' : '登录'}
						</button>
						<button className={secondary} disabled={!!busy} onClick={() => act('cancel')}>
							取消
						</button>
					</div>
				) : (
					<>
						<div className="mb-3 text-[13px] text-base-500">
							填 agent 要用的那个 Telegram 账号的手机号。它会以这个账号的身份说话，建议先用小号试。
						</div>
						<div className="flex flex-wrap items-end gap-2">
							<label className="flex flex-col gap-1">
								<span className="text-xs text-base-500">手机号（带国家区号）</span>
								<input className={`${inputCls} w-56`} value={form.phone} placeholder="+8613800000000" onChange={(e) => set('phone', e.currentTarget.value)} />
							</label>
							<button className={primary} disabled={!!busy || !form.phone} onClick={() => act('send_code', { phone: form.phone })}>
								{busy === 'send_code' ? '发送中…' : '发验证码'}
							</button>
						</div>
					</>
				)}
			</Step>

			<Step n={3} title="开自动回复" done={loggedIn && data.enabled}>
				<div className="mb-3 text-[13px] text-base-500">
					打开后，下面「参与的聊天」里的私聊和群由 agent 回复；其他聊天的消息只记下来，不回。
					{data.dry_run && (
						<>
							{' '}
							现在是预览模式：只生成预览，你批准后才发（在
							<button className="underline" onClick={() => setTab('chats')}>
								会话
							</button>
							页）。
						</>
					)}
				</div>
				<label className="flex items-center gap-2">
					<input
						type="checkbox"
						className="h-4 w-4"
						checked={data.enabled}
						disabled={!!busy || !loggedIn}
						onChange={(e) => act('enable', { on: e.currentTarget.checked }, e.currentTarget.checked ? '打开了' : '关了')}
					/>
					<span>Telegram 自动回复{!loggedIn && '（先登录）'}</span>
				</label>
			</Step>

			<section className={card}>
				<h3 className="mb-1 text-base font-medium">聊天和频道</h3>
				<div className="mb-3 text-xs text-base-400">保存后几秒内生效，不用重启。</div>
				<div className="grid gap-3 md:grid-cols-2">
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">参与的聊天（一行一个）</span>
						<textarea className={areaCls} value={lists.reply_chats} placeholder={'@friend_username\n-1001234567890'} onChange={(e) => setLists((l) => ({ ...l, reply_chats: e.currentTarget.value }))} />
						<span className="text-xs text-base-400">
							私聊填对方的 @用户名；群填数字 id（超级群以 -100 开头）。Telegram 桌面版在 设置 › 高级 › 实验性设置 里打开「Show Peer IDs in
							Profile」后，资料页能看到 id。
						</span>
						{data.channel.chats.length > 0 && (
							<span className="text-xs text-base-500">已认出：{data.channel.chats.map((c) => c.title).join('、')}</span>
						)}
					</label>
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">空闲时看的新闻频道（一行一个）</span>
						<textarea className={areaCls} value={lists.news_channels} placeholder={'@channel_name\nhttps://t.me/channel_name'} onChange={(e) => setLists((l) => ({ ...l, news_channels: e.currentTarget.value }))} />
						<span className="text-xs text-base-400">
							@用户名、t.me 链接、数字 id，或者频道在你列表里显示的名字。只读不发；agent 闲下来会刷，看到有意思的可能转给朋友。
						</span>
					</label>
				</div>
				<button className={`mt-4 ${primary}`} disabled={!!busy} onClick={saveLists}>
					保存
				</button>
			</section>
		</div>
	);
}

// The WeChat client itself (wxkit sandbox): running or not, login QR, start/stop, the virtual screen
// (noVNC in the page for debugging or a manual fix), and how it starts.
import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { twin, twinBase, type TwinWeChat } from '../lib/twin';
import { errText, useInterval } from './ui';

const DISPLAY_LABEL: Record<string, string> = { host: '桌面窗口', virtual: '虚拟屏幕' };
const LAUNCHER_LABEL: Record<string, string> = { system: 'AUR 启动器', bwrap: 'wxkit 自带（bubblewrap）', direct: '直接启动（容器里）' };
const DONE: Record<string, string> = {
	start: '微信启动了',
	stop: '微信停了',
	restart: '微信重启了',
	click_login: '点了登录，去手机上确认',
	switch_account: '点了切换账号，等二维码出来'
};
const inputCls = 'h-10 rounded-lg border border-base-200 bg-transparent px-3 dark:border-base-700';
const card = 'rounded-2xl border border-base-100 p-5 dark:border-base-850';

export default function WeChatPanel() {
	const [data, setData] = useState<TwinWeChat | null>(null);
	const [error, setError] = useState('');
	const [busy, setBusy] = useState('');
	const [tick, setTick] = useState(Date.now());
	const [draft, setDraft] = useState<Record<string, string | number>>({});
	const [showVnc, setShowVnc] = useState(false);
	// The screenshot costs the server an X capture + PNG encode every 4 s: let the owner switch it off.
	const [shots, setShots] = useState(() => localStorage.getItem('twinWeChatShots') !== 'off');
	const toggleShots = () => {
		localStorage.setItem('twinWeChatShots', shots ? 'off' : 'on');
		setShots(!shots);
	};
	const first = useRef(true);

	useInterval(async () => {
		try {
			const fresh = await twin.wechat();
			if (first.current) {
				setDraft({ ...fresh.config });
				first.current = false;
			}
			setData(fresh);
			setError('');
		} catch (e) {
			setError(errText(e));
		}
		setTick(Date.now());
	}, 4000);

	useEffect(() => {
		if (!showVnc) return;
		const onVisibility = () => {
			if (document.hidden) setShowVnc(false);
		};
		document.addEventListener('visibilitychange', onVisibility);
		const interval = setInterval(() => {
			void twin.wechatAction({ action: 'vnc_heartbeat' }).catch(() => setShowVnc(false));
		}, 10000);
		return () => {
			document.removeEventListener('visibilitychange', onVisibility);
			clearInterval(interval);
			void twin.wechatAction({ action: 'vnc_stop' }).catch(() => undefined);
		};
	}, [showVnc]);

	const openVnc = async () => {
		setBusy('vnc_start');
		try {
			setData(await twin.wechatAction({ action: 'vnc_start' }));
			setShowVnc(true);
		} catch (error) {
			toast.error(errText(error));
		} finally {
			setBusy('');
		}
	};

	const act = async (action: string, confirmText = '') => {
		if (confirmText && !confirm(confirmText)) return;
		setBusy(action);
		try {
			setData(await twin.wechatAction({ action }));
			toast.success(DONE[action] ?? '好了');
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy('');
			setTick(Date.now());
		}
	};

	const saveConfig = async () => {
		setBusy('config');
		try {
			setData(
				await twin.wechatAction({
					config: {
						display: draft.display,
						launcher: draft.launcher,
						screen: draft.screen,
						vnc_port: Number(draft.vnc_port || 0),
						novnc_port: Number(draft.novnc_port || 0)
					}
				})
			);
			toast.success('保存了；VNC 端口下次打开屏幕时生效');
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy('');
		}
	};

	if (!data) return <div className="mx-auto max-w-5xl p-4 text-sm text-base-400">{error || '读取中…'}</div>;
	const box = data.sandbox;
	const login = data.login;
	const virtual = box.display === 'virtual';
	const novncUrl = box.novnc_port
		? data.novnc_public || `${location.protocol}//${location.hostname}:${box.novnc_port}/vnc.html?autoconnect=1&resize=scale&reconnect=1`
		: '';
	const statusText = !box.running
		? '没在运行'
		: box.logged_in
			? `已登录 ${box.account ?? ''}`
			: login?.status === 'waiting'
				? '等扫码登录'
				: login?.button
					? `窗口上是「${login.button}」`
					: '启动了，还没登录';
	const field = (k: string) => (draft[k] ?? '') as string;
	const setField = (k: string, v: string) => setDraft((d) => ({ ...d, [k]: v }));

	return (
		<div className="mx-auto max-w-5xl p-4 text-sm">
			<div className="grid gap-3 md:grid-cols-2">
				<section className={card}>
					<div className="flex items-center gap-3">
						<span
							className={`h-3 w-3 shrink-0 rounded-full ${box.logged_in ? 'bg-emerald-500' : box.running ? 'bg-amber-400' : 'bg-base-300 dark:bg-base-700'}`}
						></span>
						<h3 className="text-base font-medium">{statusText}</h3>
					</div>
					<dl className="mt-3 grid grid-cols-[6rem_1fr] gap-y-1.5 text-[13px]">
						<dt className="text-base-400">实例</dt>
						<dd>{box.instance}</dd>
						<dt className="text-base-400">显示</dt>
						<dd>
							{box.display ? DISPLAY_LABEL[box.display] ?? box.display : '—'}
							{box.x_display && `（${box.x_display}）`}
						</dd>
						<dt className="text-base-400">启动方式</dt>
						<dd>
							{box.launcher ? LAUNCHER_LABEL[box.launcher] ?? box.launcher : '—'}
							{data.container && ' · 容器'}
						</dd>
						<dt className="text-base-400">数据库密钥</dt>
						<dd>
							{box.keys?.missing?.length ? (
								<span className="text-amber-600">缺 {box.keys.missing.join('、')}：重启后重新登录一次</span>
							) : box.logged_in ? (
								'未发现缺失'
							) : (
								'—'
							)}
						</dd>
						{box.screen_notes.map((note) => (
							<div key={note} className="contents">
								<dt className="text-base-400">提示</dt>
								<dd className="text-amber-600">{note}</dd>
							</div>
						))}
					</dl>
					<div className="mt-4 flex flex-wrap gap-2">
						{!box.running ? (
							<button
								className="h-10 rounded-lg bg-base-900 px-5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
								disabled={!!busy}
								onClick={() => act('start')}
							>
								{busy === 'start' ? '启动中…' : '启动微信'}
							</button>
						) : (
							<>
								<button
									className="h-10 rounded-lg border border-base-200 px-4 hover:bg-base-50 disabled:opacity-40 dark:border-base-700 dark:hover:bg-base-850"
									disabled={!!busy}
									onClick={() => act('restart', '重启微信？可能要重新扫码登录。')}
								>
									{busy === 'restart' ? '重启中…' : '重启'}
								</button>
								<button
									className="h-10 rounded-lg border border-red-200 px-4 text-red-600 hover:bg-red-50 disabled:opacity-40 dark:border-red-900/60 dark:hover:bg-red-900/20"
									disabled={!!busy}
									onClick={() => act('stop', '停掉微信？agent 会收不到也发不出消息。')}
								>
									{busy === 'stop' ? '停止中…' : '停止'}
								</button>
							</>
						)}
					</div>
				</section>

				<section className={card}>
					<h3 className="mb-3 text-base font-medium">登录</h3>
					{!box.running ? (
						<div className="text-base-400">微信没在运行，先启动。</div>
					) : box.logged_in ? (
						<div className="text-base-500">已经登录了。</div>
					) : login?.has_qr ? (
						<>
							<img
								className="h-56 w-56 rounded-lg border border-base-100 bg-white p-2 dark:border-base-800"
								src={`${twinBase()}/api/wechat/qr.png?t=${tick}`}
								alt="微信登录二维码"
							/>
							<div className="mt-2 text-xs text-base-500">用手机微信扫码，二维码过期会自动换新的。</div>
						</>
					) : login?.button ? (
						<>
							<div className="text-base-500">窗口上是「{login.button}」（记住的账号）。</div>
							<div className="mt-3 flex flex-wrap gap-2">
								<button
									className="h-10 rounded-lg bg-base-900 px-5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
									disabled={!!busy}
									onClick={() => act('click_login')}
								>
									点登录（然后手机上确认）
								</button>
								<button className="h-10 rounded-lg border border-base-200 px-4 disabled:opacity-40 dark:border-base-700" disabled={!!busy} onClick={() => act('switch_account')}>
									换账号扫码
								</button>
							</div>
						</>
					) : (
						<div className="text-base-400">
							还没看到二维码或登录按钮{login?.error && `（${login.error}）`}。等几秒；一直没有就打开下面的屏幕看看。
						</div>
					)}
				</section>
			</div>

			<section className={`mt-3 ${card}`}>
				<div className="mb-3 flex flex-wrap items-center gap-2">
					<h3 className="text-base font-medium">屏幕</h3>
					{virtual && box.running && (
						<>
							{!showVnc && (
								<label className="ml-auto flex items-center gap-1.5 text-[13px] text-base-500">
									<input type="checkbox" className="h-4 w-4" checked={shots} onChange={toggleShots} />
									自动截图
								</label>
							)}
							<button className={`${showVnc ? 'ml-auto ' : ''}h-9 rounded-lg border border-base-200 px-3 disabled:opacity-40 dark:border-base-700`} disabled={!!busy} onClick={() => showVnc ? setShowVnc(false) : void openVnc()}>
								{showVnc ? '关闭远程操作' : '开启远程操作（noVNC）'}
							</button>
						</>
					)}
				</div>
				{!box.running ? (
					<div className="text-base-400">微信没在运行。</div>
				) : !virtual ? (
					<div className="text-base-500">微信画在桌面上（{box.display ?? '桌面'}），直接在桌面上看。</div>
				) : showVnc && novncUrl ? (
					<>
						<iframe title="微信屏幕" src={novncUrl} className="h-[70vh] w-full rounded-lg border border-base-100 bg-black dark:border-base-800"></iframe>
						<div className="mt-2 text-xs text-base-400">
							鼠标键盘直接操作微信。服务器上要先把 noVNC 端口 {box.novnc_port} 转到本机（ssh -L {box.novnc_port}:127.0.0.1:{box.novnc_port}）。
						</div>
					</>
				) : !shots ? (
					<div className="text-base-400">自动截图关着（省服务器资源）。要看就勾上「自动截图」，或开启远程操作。</div>
				) : (
					<>
						<img
							className="max-h-[60vh] rounded-lg border border-base-100 dark:border-base-800"
							src={`${twinBase()}/api/wechat/screen.png?t=${tick}`}
							alt="虚拟屏幕截图"
						/>
						<div className="mt-2 text-xs text-base-400">
							截图，每 4 秒刷新。远程操作只在这里开启时运行，关闭页面后自动停止。
						</div>
					</>
				)}
			</section>

			<section className={`mt-3 ${card}`}>
				<h3 className="mb-1 text-base font-medium">启动设置</h3>
				<div className="mb-3 text-xs text-base-400">显示和启动方式改完要重启微信；VNC 端口下次开启远程操作时生效。</div>
				<div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">显示</span>
						<select className={inputCls} value={field('display')} onChange={(e) => setField('display', e.currentTarget.value)}>
							<option value="auto">自动（有桌面用桌面，没有用虚拟屏幕）</option>
							<option value="host">桌面窗口</option>
							<option value="virtual" disabled={!data.can_virtual}>
								虚拟屏幕{data.can_virtual ? '' : '（没装 Xvfb）'}
							</option>
						</select>
					</label>
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">启动方式</span>
						<select className={inputCls} value={field('launcher')} onChange={(e) => setField('launcher', e.currentTarget.value)}>
							<option value="auto">自动</option>
							<option value="system">AUR 启动器（wechat-universal）</option>
							<option value="bwrap">wxkit 自带（bubblewrap）</option>
							<option value="direct">直接启动（容器里用）</option>
						</select>
					</label>
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">虚拟屏幕大小</span>
						<input className={inputCls} value={field('screen')} onChange={(e) => setField('screen', e.currentTarget.value)} placeholder="1280x860" />
					</label>
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">VNC 端口（0 = 关）{data.can_vnc ? '' : ' · 没装 x11vnc'}</span>
						<input type="number" className={inputCls} value={field('vnc_port')} onChange={(e) => setField('vnc_port', e.currentTarget.value)} />
					</label>
					<label className="flex flex-col gap-1">
						<span className="text-xs text-base-500">noVNC 网页端口（0 = 关）{data.can_novnc ? '' : ' · 没装 novnc'}</span>
						<input type="number" className={inputCls} value={field('novnc_port')} onChange={(e) => setField('novnc_port', e.currentTarget.value)} />
					</label>
				</div>
				<button
					className="mt-4 h-10 rounded-lg bg-base-900 px-5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
					disabled={!!busy}
					onClick={saveConfig}
				>
					保存
				</button>
			</section>
		</div>
	);
}

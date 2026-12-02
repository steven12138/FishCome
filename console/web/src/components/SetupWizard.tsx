// First-run wizard (profiles/starter ships agent.setup_done = false): who it is, which model,
// WeChat login, how it replies. Everything it sets is an ordinary setting, editable later.
import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { twin, twinBase, refreshTwin, setTab, type TwinProvider, type TwinSettings, type TwinWeChat } from '../lib/twin';
import { errText, useInterval } from './ui';

const inputCls = 'h-10 rounded-lg border border-base-200 bg-transparent px-3 outline-none focus:border-sky-400 dark:border-base-700';
const areaCls = 'resize-y rounded-lg border border-base-200 bg-transparent px-3 py-2 outline-none focus:border-sky-400 dark:border-base-700';
const primary = 'h-10 rounded-lg bg-base-900 px-5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900';
const secondary = 'h-10 rounded-lg border border-base-200 px-4 hover:bg-base-50 disabled:opacity-40 dark:border-base-700 dark:hover:bg-base-850';
const STEPS = ['你是谁', '模型', '登录微信', '怎么回复', '完成'];
const PERSONA_EXAMPLE = '比如：说话短，一句话能说清就不展开；常用“哈哈”“好耶”；不用句号；熟人之间随便开玩笑，不讲大道理。';

const fieldValue = (info: TwinSettings | null, section: string, key: string) =>
	info?.sections.find((s) => s.id === section)?.fields.find((f) => f.key === key);

export default function SetupWizard({ onClose }: { onClose: () => void }) {
	const [step, setStep] = useState(0);
	const [busy, setBusy] = useState(false);
	const [info, setInfo] = useState<TwinSettings | null>(null);
	const [services, setServices] = useState<TwinProvider[]>([]);
	const [wechat, setWechat] = useState<TwinWeChat | null>(null);
	const [wechatError, setWechatError] = useState('');
	const [tick, setTick] = useState(Date.now());
	const [form, setForm] = useState({
		owner_name: '',
		self_identity: '',
		persona: '',
		deepseek_key: '',
		model: '',
		dry_run: true,
		groups: 'mentions'
	});
	const set = (k: keyof typeof form, v: string | boolean) => setForm((f) => ({ ...f, [k]: v }));

	const load = async () => {
		const [settings, providers] = await Promise.all([twin.settings(), twin.providers()]);
		setInfo(settings);
		setServices(providers.providers);
		return settings;
	};
	useEffect(() => {
		load()
			.then((settings) => {
				const v = (section: string, key: string) => fieldValue(settings, section, key)?.value;
				setForm((f) => ({
					...f,
					owner_name: v('agent_identity', 'owner_name') === '我' ? '' : v('agent_identity', 'owner_name') ?? '',
					self_identity: v('agent_identity', 'self_identity') ?? '',
					persona: v('agent_identity', 'persona') ?? '',
					model: v('llm', 'focus_backend') ?? '',
					dry_run: v('agent_identity', 'dry_run') ?? true,
					groups: v('groups', 'mode') ?? 'mentions'
				}));
			})
			.catch((e) => toast.error(errText(e)));
	}, []);

	useInterval(
		async () => {
			if (step !== 2) return;
			try {
				setWechat(await twin.wechat());
				setWechatError('');
			} catch (e) {
				setWechatError(errText(e));
			}
			setTick(Date.now());
		},
		4000,
		[step]
	);

	const run = async (fn: () => Promise<unknown>, next = true) => {
		setBusy(true);
		try {
			await fn();
			if (next) setStep((s) => s + 1);
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy(false);
		}
	};

	const saveIdentity = () =>
		run(() =>
			twin.saveSettings({
				agent: { owner_name: form.owner_name.trim() || '我', self_identity: form.self_identity.trim(), persona: form.persona }
			})
		);

	const deepseek = services.find((s) => s.name === 'deepseek');
	const readyServices = services.filter((s) => s.ready);
	const modelField = fieldValue(info, 'llm', 'focus_backend');
	const saveDeepseekKey = () =>
		run(async () => {
			await twin.saveProviders(
				services.map((s) => ({
					name: s.name,
					base_url: s.base_url,
					models: s.models,
					previous_name: s.name,
					api_key: s.name === 'deepseek' ? form.deepseek_key.trim() : undefined
				}))
			);
			set('deepseek_key', '');
			await load();
			toast.success('DeepSeek 密钥保存了');
		}, false);
	const saveModel = () =>
		run(() => twin.saveSettings({ llm: { focus_backend: form.model, backend: form.model, writer_backend: '' } }));

	const saveReplies = () => run(() => twin.saveSettings({ agent: { dry_run: form.dry_run }, groups: { mode: form.groups } }));

	const finish = () =>
		run(async () => {
			await twin.saveSettings({ agent_setup: { setup_done: true } });
			await refreshTwin();
			toast.success('设置好了');
			onClose();
		}, false);

	const box = wechat?.sandbox;
	const chosenReady = services.find((s) => s.name === form.model.split(':')[0])?.ready;

	return (
		<div className="fixed inset-0 z-[9999] overflow-y-auto bg-white dark:bg-base-950">
			<div className="mx-auto max-w-2xl p-6 text-sm">
				<div className="mb-6 flex items-center gap-3">
					<h2 className="text-xl font-semibold">🐟 第一次设置</h2>
					<button className="ml-auto text-xs text-base-400 hover:underline" onClick={onClose}>
						稍后再说
					</button>
				</div>
				<ol className="mb-6 flex flex-wrap gap-2 text-xs">
					{STEPS.map((title, i) => (
						<li
							key={title}
							className={`rounded-full px-3 py-1 ${i === step ? 'bg-base-900 text-white dark:bg-base-100 dark:text-base-900' : i < step ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300' : 'bg-base-100 text-base-500 dark:bg-base-850'}`}
						>
							{i + 1}. {title}
						</li>
					))}
				</ol>

				{step === 0 && (
					<div className="flex flex-col gap-4">
						<p className="text-base-500">它用一个微信小号聊天。先告诉它你是谁、它是谁。这些以后都能在「设置 › 基本」里改。</p>
						<label className="flex flex-col gap-1">
							<span className="text-[13px]">你的称呼</span>
							<input className={inputCls} value={form.owner_name} placeholder="比如 小鱼；群里别人怎么叫你" onChange={(e) => set('owner_name', e.currentTarget.value)} />
						</label>
						<label className="flex flex-col gap-1">
							<span className="text-[13px]">它自己的名字（可以空着）</span>
							<input className={inputCls} value={form.self_identity} placeholder="空着 = 以你的身份说话；填了 = 它是一个有自己名字的角色" onChange={(e) => set('self_identity', e.currentTarget.value)} />
						</label>
						<label className="flex flex-col gap-1">
							<span className="text-[13px]">说话风格 / 人设（可以空着）</span>
							<textarea className={areaCls} rows={5} value={form.persona} placeholder={PERSONA_EXAMPLE} onChange={(e) => set('persona', e.currentTarget.value)} />
							<span className="text-xs text-base-400">聊天记录攒起来以后，它也会从你过去的真实回复里学口吻。</span>
						</label>
						<div className="flex justify-end">
							<button className={primary} disabled={busy} onClick={saveIdentity}>
								下一步
							</button>
						</div>
					</div>
				)}

				{step === 1 && (
					<div className="flex flex-col gap-4">
						<p className="text-base-500">它想事情、说话都要一个大模型。最省事的是 DeepSeek（按量付费，一个密钥就行）。</p>
						<div className="rounded-xl border border-base-200 p-4 dark:border-base-800">
							<div className="mb-2 flex items-center gap-2">
								<span className={`h-2.5 w-2.5 rounded-full ${deepseek?.ready ? 'bg-emerald-500' : 'bg-amber-400'}`}></span>
								<span className="font-medium">DeepSeek</span>
								<span className="text-xs text-base-400">{deepseek?.ready ? (deepseek.key_source === 'env' ? '密钥在 .env 里' : '有密钥了') : '还没有密钥'}</span>
							</div>
							{deepseek?.key_source !== 'env' && (
								<div className="flex flex-wrap gap-2">
									<input
										type="password"
										autoComplete="off"
										className={`${inputCls} min-w-64 flex-1`}
										placeholder="sk-…（在 platform.deepseek.com 的 API keys 页创建）"
										value={form.deepseek_key}
										onChange={(e) => set('deepseek_key', e.currentTarget.value)}
									/>
									<button className={secondary} disabled={busy || !form.deepseek_key.trim()} onClick={saveDeepseekKey}>
										保存密钥
									</button>
								</div>
							)}
						</div>
						<div className="text-xs text-base-500">
							其他能用的：
							{services
								.filter((s) => s.name !== 'deepseek')
								.map((s) => (
									<span key={s.name} className="mr-3 inline-flex items-center gap-1">
										<span className={`h-2 w-2 rounded-full ${s.ready ? 'bg-emerald-500' : 'bg-base-300 dark:bg-base-700'}`}></span>
										{s.label ?? s.name}
									</span>
								))}
							。ChatGPT 订阅要先 codex login；别的 OpenAI 兼容服务以后在「设置 › 模型与 API」里加。
						</div>
						<label className="flex flex-col gap-1">
							<span className="text-[13px]">用哪个模型（主循环、写回复和后台都先用它，以后可以分开设）</span>
							<select className={inputCls} value={form.model} onChange={(e) => set('model', e.currentTarget.value)}>
								{(modelField?.options ?? []).map((o) => (
									<option key={o} value={o}>
										{modelField?.option_labels?.[o] ?? o}
									</option>
								))}
							</select>
							{!readyServices.length && <span className="text-xs text-amber-600">现在没有能用的服务：先填 DeepSeek 密钥。</span>}
							{!!readyServices.length && chosenReady === false && <span className="text-xs text-amber-600">选的这个服务还不能用（看括号里的原因）。</span>}
						</label>
						<div className="flex justify-between">
							<button className={secondary} onClick={() => setStep(0)}>
								上一步
							</button>
							<button className={primary} disabled={busy || !form.model} onClick={saveModel}>
								下一步
							</button>
						</div>
					</div>
				)}

				{step === 2 && (
					<div className="flex flex-col gap-4">
						<p className="text-base-500">
							用<b>一个小号</b>扫码（别用你的主号）：它会以这个号的身份收发消息。第一次登录后，它会把最近 30 个会话的消息读进来当历史，只记录不回复。
						</p>
						{wechatError ? (
							<div className="text-amber-600">{wechatError}</div>
						) : !box ? (
							<div className="text-base-400">读取中…</div>
						) : box.logged_in ? (
							<div className="rounded-xl bg-emerald-50 p-4 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-300">已登录 {box.account}</div>
						) : !box.running ? (
							<button className={`${primary} self-start`} disabled={busy} onClick={() => run(() => twin.wechatAction({ action: 'start' }), false)}>
								启动微信
							</button>
						) : wechat?.login?.has_qr ? (
							<div>
								<img
									className="h-56 w-56 rounded-lg border border-base-100 bg-white p-2 dark:border-base-800"
									src={`${twinBase()}/api/wechat/qr.png?t=${tick}`}
									alt="微信登录二维码"
								/>
								<div className="mt-2 text-xs text-base-500">用手机微信扫码，然后在手机上确认。二维码过期会自动换新的。</div>
							</div>
						) : wechat?.login?.button ? (
							<button className={`${primary} self-start`} disabled={busy} onClick={() => run(() => twin.wechatAction({ action: 'click_login' }), false)}>
								点登录（然后手机上确认）
							</button>
						) : (
							<div className="text-base-400">等微信出二维码…（一直没有就去「微信」页打开屏幕看看）</div>
						)}
						<div className="flex justify-between">
							<button className={secondary} onClick={() => setStep(1)}>
								上一步
							</button>
							<button className={primary} onClick={() => setStep(3)}>
								{box?.logged_in ? '下一步' : '先跳过'}
							</button>
						</div>
					</div>
				)}

				{step === 3 && (
					<div className="flex flex-col gap-4">
						<label className="flex cursor-pointer items-start gap-3 rounded-xl border border-base-200 p-4 dark:border-base-800">
							<input type="checkbox" className="mt-0.5 size-5" checked={form.dry_run} onChange={(e) => set('dry_run', e.currentTarget.checked)} />
							<span>
								<span className="font-medium">预览模式（推荐先开着）</span>
								<span className="mt-1 block text-xs text-base-500">
									它只写草稿，你在「会话」页点发送才发出去。用顺手了再在顶栏切成自动发送，也可以只给某个聊天开自动。
								</span>
							</span>
						</label>
						<label className="flex flex-col gap-1">
							<span className="text-[13px]">群聊里</span>
							<select className={inputCls} value={form.groups} onChange={(e) => set('groups', e.currentTarget.value)}>
								<option value="mentions">只在被 @ 或被回复时说话</option>
								<option value="relevant">看整段聊天，和它有关就说</option>
								<option value="observe">只看不说</option>
								<option value="off">不参与群聊</option>
							</select>
						</label>
						<div className="text-xs text-base-500">
							还可以以后再弄：Telegram（顶部「Telegram」页）、能在哪些聊天主动开话题（「主动」页）、主人的 wxid（「设置 › 基本」）。
						</div>
						<div className="flex justify-between">
							<button className={secondary} onClick={() => setStep(2)}>
								上一步
							</button>
							<button className={primary} disabled={busy} onClick={saveReplies}>
								下一步
							</button>
						</div>
					</div>
				)}

				{step === 4 && (
					<div className="flex flex-col gap-4">
						<p>设置好了。接下来：</p>
						<ul className="list-disc space-y-1 pl-5 text-base-500">
							<li>「会话」页看每个聊天、它的草稿和为什么这么回。</li>
							<li>「主循环」页看它此刻在想什么。</li>
							<li>任何时候都能在一个聊天里点「接管」自己回。</li>
						</ul>
						<div className="flex justify-between">
							<button className={secondary} onClick={() => setStep(3)}>
								上一步
							</button>
							<button
								className={primary}
								disabled={busy}
								onClick={() => {
									setTab('chats');
									void finish();
								}}
							>
								开始用
							</button>
						</div>
					</div>
				)}
			</div>
		</div>
	);
}

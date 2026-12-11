// Twin's settings, one page per topic (the bridge says which block goes on which page), plus the
// model services (built-in + OpenAI-compatible) on the 「模型与 API」 page.
import { useEffect, useState } from 'react';
import { toast } from 'sonner';
import { twin, twinBase, refreshTwin, type TwinBlocked, type TwinField, type TwinSettings, type TwinProvider } from '../lib/twin';
import { ConfirmDialog, errText } from './ui';
import ModelChains, { CHAIN_KEYS } from './ModelChains';
import GemPanel from './GemPanel';

type Editable = TwinProvider & { api_key?: string; previous_name?: string; modelsText: string; fetched?: string[]; open?: boolean };
const PRESETS: { label: string; name: string; base_url: string }[] = [
	{ label: 'OpenAI', name: 'openai', base_url: 'https://api.openai.com/v1' },
	{ label: 'OpenRouter', name: 'openrouter', base_url: 'https://openrouter.ai/api/v1' },
	{ label: '硅基流动', name: 'siliconflow', base_url: 'https://api.siliconflow.cn/v1' },
	{ label: '本机 Ollama', name: 'ollama', base_url: 'http://127.0.0.1:11434/v1' },
	{ label: '自定义', name: '', base_url: 'https://' }
];
const id = (section: string, key: string) => `${section}.${key}`;
const toDraft = (f: TwinField) => (f.kind === 'lines' ? (f.value ?? []).join('\n') : f.value ?? '');
const inputCls = 'h-10 rounded-lg border border-base-200 bg-transparent px-3 outline-none focus:border-sky-400 dark:border-base-700';
const areaCls = 'resize-y rounded-lg border border-base-200 bg-transparent px-3 py-2 outline-none focus:border-sky-400 dark:border-base-700';
const card = 'mb-4 rounded-2xl border border-base-100 p-5 dark:border-base-850';
const draftsOf = (data: TwinSettings) => {
	const d: Record<string, any> = {};
	for (const s of data.sections) for (const f of s.fields) d[id(s.id, f.key)] = toDraft(f);
	return d;
};

export default function SettingsPanel() {
	const [info, setInfo] = useState<TwinSettings | null>(null);
	const [draft, setDraft] = useState<Record<string, any>>({});
	const [error, setError] = useState('');
	const [saving, setSaving] = useState(false);
	const [confirmLive, setConfirmLive] = useState(false);
	const [restartNote, setRestartNote] = useState<string[]>([]);
	const [page, setPage] = useState('basic');
	const [providers, setProviders] = useState<Editable[]>([]);
	const [providersDirty, setProvidersDirty] = useState(false);
	const [providersSaving, setProvidersSaving] = useState(false);
	const [testing, setTesting] = useState<Record<number, boolean>>({});

	const reset = (data: TwinSettings) => {
		setInfo(data);
		setDraft(draftsOf(data));
	};
	const loadProviders = async () => {
		const data = await twin.providers();
		setProviders(data.providers.map((p) => ({ ...p, previous_name: p.name, modelsText: p.models.join('\n') })));
		setProvidersDirty(false);
	};
	useEffect(() => {
		(async () => {
			try {
				reset(await twin.settings());
				await loadProviders();
			} catch (e) {
				setError(errText(e));
			}
		})();
	}, []);

	if (!info) return <div className="p-4 text-sm text-base-400">{error || '读取中…'}</div>;
	const pages = [...(info.pages ?? []), { id: 'blacklist', title: '黑名单' }];
	const changes = info.sections.flatMap((s) =>
		s.fields.filter((f) => String(draft[id(s.id, f.key)]) !== String(toDraft(f))).map((f) => ({ section: s.id, field: f }))
	);
	const changedPages = new Set(changes.map((c) => info.sections.find((s) => s.id === c.section)?.page ?? ''));
	const goingLive = changes.some((c) => c.field.key === 'dry_run' && draft[id(c.section, 'dry_run')] === false);
	const setValue = (name: string, value: any) => setDraft((d) => ({ ...d, [name]: value }));

	const save = async () => {
		if (!changes.length || saving) return;
		const payload: Record<string, Record<string, unknown>> = {};
		for (const { section, field } of changes) {
			let value = draft[id(section, field.key)];
			if (field.kind === 'lines') value = String(value ?? '').split('\n');
			(payload[section] ??= {})[field.key] = value;
		}
		setSaving(true);
		try {
			const result = await twin.saveSettings(payload);
			reset(result);
			setRestartNote(result.restart);
			toast.success(result.restart.length ? `已保存；${result.restart.join('、')} 要重启桥才生效` : '已保存并生效');
			refreshTwin();
		} catch (e) {
			setError(errText(e));
			toast.error(errText(e));
		} finally {
			setSaving(false);
		}
	};

	const patchProvider = (i: number, patch: Partial<Editable>, dirty = true) => {
		setProviders((list) => list.map((p, j) => (j === i ? { ...p, ...patch } : p)));
		if (dirty) setProvidersDirty(true);
	};
	const addProvider = (preset: (typeof PRESETS)[number]) => {
		setProviders((list) => [
			...list,
			{ name: preset.name, base_url: preset.base_url, models: [], has_key: false, key_tail: '', modelsText: '', api_key: '', open: true }
		]);
		setProvidersDirty(true);
	};
	const removeProvider = (i: number) => {
		if (!confirm(`删掉服务「${providers[i].name || '（没起名）'}」？`)) return;
		setProviders((list) => list.filter((_, j) => j !== i));
		setProvidersDirty(true);
	};
	const testProvider = async (i: number) => {
		const p = providers[i];
		setTesting((t) => ({ ...t, [i]: true }));
		try {
			const r = await twin.testProvider({ name: p.previous_name, base_url: p.base_url, api_key: p.api_key || undefined });
			patchProvider(i, { fetched: r.models }, false);
			toast.success(r.note ?? `连上了，有 ${r.models.length} 个模型；点下面的模型名加进去`);
		} catch (e) {
			toast.error(`连不上：${errText(e)}`);
		} finally {
			setTesting((t) => ({ ...t, [i]: false }));
		}
	};
	const pickModel = (i: number, model: string) => {
		const list = providers[i].modelsText.split('\n').map((x) => x.trim()).filter(Boolean);
		if (!list.includes(model)) patchProvider(i, { modelsText: [...list, model].join('\n') });
	};
	const saveProviders = async () => {
		setProvidersSaving(true);
		try {
			await twin.saveProviders(
				providers.map((p) => ({
					name: p.name.trim(),
					base_url: p.base_url.trim(),
					api_key: p.api_key || undefined,
					previous_name: p.previous_name,
					models: p.modelsText.split('\n').map((x) => x.trim()).filter(Boolean)
				}))
			);
			await loadProviders();
			const pending = Object.fromEntries(changes.map((c) => [id(c.section, c.field.key), draft[id(c.section, c.field.key)]]));
			const fresh = await twin.settings();
			setInfo(fresh);
			setDraft({ ...draftsOf(fresh), ...pending });
			toast.success('服务保存了，可以在下面「谁来干什么」里选');
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setProvidersSaving(false);
		}
	};

	return (
		<>
			<ConfirmDialog
				show={confirmLive}
				title="关闭预览模式？"
				message="保存后 agent 会直接用账号给参与的会话发消息，不再等你审批。"
				confirmLabel="确定保存"
				onConfirm={save}
				onClose={() => setConfirmLive(false)}
			/>
			<div className="mx-auto flex max-w-6xl gap-6 p-4 text-sm">
				<nav className="hidden w-44 shrink-0 md:block">
					<div className="sticky top-4 flex flex-col gap-1">
						{pages.map((pg) => (
							<button
								key={pg.id}
								className={`flex h-10 items-center rounded-lg px-3 text-left transition ${
									page === pg.id ? 'bg-base-900 text-white dark:bg-base-100 dark:text-base-900' : 'hover:bg-base-50 dark:hover:bg-base-850'
								}`}
								onClick={() => setPage(pg.id)}
							>
								{pg.title}
								{changedPages.has(pg.id) && <span className="ml-auto h-2 w-2 rounded-full bg-amber-500" title="有没保存的改动"></span>}
							</button>
						))}
						<a className="mt-3 px-3 text-xs text-base-400 underline" href={`${twinBase()}/config`} target="_blank" rel="noreferrer">
							旧版设置页
						</a>
					</div>
				</nav>

				<div className="min-w-0 flex-1">
					<select className={`mb-3 ${inputCls} w-full md:hidden`} value={page} onChange={(e) => setPage(e.currentTarget.value)}>
						{pages.map((pg) => (
							<option key={pg.id} value={pg.id}>
								{pg.title}
							</option>
						))}
					</select>

					{!!restartNote.length && (
						<div className="mb-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-amber-800 dark:border-amber-900 dark:bg-amber-950 dark:text-amber-300">
							要重启 twin 桥才生效：{restartNote.join('、')}
						</div>
					)}

					{page === 'models' && (
						<>
							<section className={card}>
								<div className="mb-1 flex items-center gap-2">
									<h3 className="text-base font-medium">模型服务</h3>
									<span className="text-xs text-base-400">内置的四个 + 你加的 OpenAI 兼容服务</span>
								</div>
								<div className="mb-4 text-xs text-base-500">
									每个服务列出它的模型；下面「谁来干什么」从这些模型里选。绿点 = 现在能用。
								</div>
								<div className="flex flex-col gap-3">
									{providers.length ? (
										providers.map((p, i) => {
											const modelCount = p.modelsText.split('\n').filter((x) => x.trim()).length;
											return (
												<div key={i} className="rounded-xl border border-base-200 dark:border-base-800">
													<button className="flex w-full items-center gap-3 px-4 py-3 text-left" onClick={() => patchProvider(i, { open: !p.open }, false)}>
														<span
															className={`h-2.5 w-2.5 shrink-0 rounded-full ${p.ready === false ? 'bg-amber-400' : 'bg-emerald-500'}`}
															title={p.note || '能用'}
														></span>
														<span className="font-medium">{p.label || p.name || '（没起名）'}</span>
														{p.builtin && <span className="rounded bg-base-100 px-1.5 text-[11px] text-base-500 dark:bg-base-850">内置</span>}
														<span className="truncate text-xs text-base-400">{p.ready === false ? p.note : p.base_url}</span>
														<span className="ml-auto shrink-0 text-xs text-base-400">
															{p.kind === 'cli' || p.kind === 'login'
																? ''
																: `${p.api_key ? '新密钥' : p.has_key ? (p.key_source === 'env' ? '密钥在 .env' : `密钥 ••••${p.key_tail}`) : '没密钥'} · `}
															{modelCount || (p.kind === 'cli' ? '默认' : 0)} 个模型
														</span>
														<span className={`text-base-400 transition ${p.open ? 'rotate-90' : ''}`}>›</span>
													</button>
													{p.open && (
														<div className="grid gap-3 border-t border-base-100 p-4 sm:grid-cols-2 dark:border-base-800">
															{p.builtin ? (
																p.hint && <div className="text-xs text-base-500 sm:col-span-2">{p.hint}</div>
															) : (
																<>
																	<label className="flex flex-col gap-1">
																		<span className="text-xs text-base-500">名字（选模型时显示，别用冒号）</span>
																		<input className={inputCls} value={p.name} onChange={(e) => patchProvider(i, { name: e.currentTarget.value })} />
																	</label>
																	<label className="flex flex-col gap-1">
																		<span className="text-xs text-base-500">地址（一般以 /v1 结尾）</span>
																		<input className={inputCls} value={p.base_url} onChange={(e) => patchProvider(i, { base_url: e.currentTarget.value })} />
																	</label>
																</>
															)}
															{(p.kind === 'api' || p.kind === 'openai') &&
																(p.key_source === 'env' ? (
																	<div className="text-xs text-base-500 sm:col-span-2">密钥来自 .env / 环境变量（{p.key_env}），要换就改那里。</div>
																) : (
																	<label className="flex flex-col gap-1 sm:col-span-2">
																		<span className="text-xs text-base-500">API Key{p.has_key ? '（留空就用已保存的）' : ''}</span>
																		<input
																			type="password"
																			autoComplete="off"
																			className={inputCls}
																			placeholder={p.has_key ? `已保存 ••••${p.key_tail}` : 'sk-…'}
																			value={p.api_key ?? ''}
																			onChange={(e) => patchProvider(i, { api_key: e.currentTarget.value })}
																		/>
																	</label>
																))}
															<label className="flex flex-col gap-1 sm:col-span-2">
																<span className="text-xs text-base-500">模型（一行一个{p.kind === 'cli' ? '；留空 = CLI 默认模型' : ''}）</span>
																<textarea rows={3} className={areaCls} value={p.modelsText} onChange={(e) => patchProvider(i, { modelsText: e.currentTarget.value })}></textarea>
															</label>
															{!!p.fetched?.length && (
																<div className="sm:col-span-2">
																	<div className="mb-1 text-xs text-base-500">这个服务有的模型（点一下加进上面）：</div>
																	<div className="flex max-h-40 flex-wrap gap-1.5 overflow-y-auto">
																		{p.fetched.map((m) => (
																			<button
																				key={m}
																				className="h-8 rounded-lg border border-base-200 px-2.5 text-xs hover:border-sky-400 dark:border-base-700"
																				onClick={() => pickModel(i, m)}
																			>
																				{m}
																			</button>
																		))}
																	</div>
																</div>
															)}
															<div className="flex gap-2 sm:col-span-2">
																<button
																	className="h-10 rounded-lg border border-base-200 px-4 disabled:opacity-40 dark:border-base-700"
																	disabled={testing[i]}
																	onClick={() => testProvider(i)}
																>
																	{testing[i] ? '检查中…' : p.kind === 'cli' || p.kind === 'login' ? '检查能不能用' : '测试连接 / 拉模型列表'}
																</button>
																{!p.builtin && (
																	<button
																		className="ml-auto h-10 rounded-lg border border-red-200 px-4 text-red-600 hover:bg-red-50 dark:border-red-900/60 dark:hover:bg-red-900/20"
																		onClick={() => removeProvider(i)}
																	>
																		删除
																	</button>
																)}
															</div>
														</div>
													)}
												</div>
											);
										})
									) : (
										<div className="rounded-xl border border-dashed border-base-200 px-4 py-6 text-center text-base-400 dark:border-base-800">没有服务</div>
									)}
								</div>
								<div className="mt-3 flex flex-wrap items-center gap-2">
									<span className="text-xs text-base-500">添加 OpenAI 兼容服务：</span>
									{PRESETS.map((preset) => (
										<button
											key={preset.label}
											className="h-9 rounded-lg border border-base-200 px-3 hover:bg-base-50 dark:border-base-700 dark:hover:bg-base-850"
											onClick={() => addProvider(preset)}
										>
											+ {preset.label}
										</button>
									))}
									<button
										className="ml-auto h-10 rounded-lg bg-base-900 px-5 text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
										disabled={!providersDirty || providersSaving}
										onClick={saveProviders}
									>
										{providersSaving ? '保存中…' : '保存服务'}
									</button>
								</div>
							</section>

							{!!info.models?.length && (
								<section className={card}>
									<h3 className="mb-3 text-base font-medium">现在实际在用的</h3>
									<div className="grid gap-x-6 gap-y-3 md:grid-cols-2">
										{info.models.map((row) => (
											<div key={row.role} className="min-w-0">
												<div className="text-xs text-base-500">{row.role}</div>
												<div className="break-all font-mono text-[12px]">
													{row.models.length ? (
														row.models.map((m, i) => (
															<span key={m}>
																{i ? ' → ' : ''}
																<span className={i ? 'text-base-400' : ''}>{m}</span>
															</span>
														))
													) : (
														<span className="text-base-400">没有可用的</span>
													)}
													{row.note && <span className="ml-1 font-sans text-[11px] text-base-400">（{row.note}）</span>}
												</div>
											</div>
										))}
									</div>
									<div className="mt-2 text-[11px] text-base-400">→ 后面是出错时依次换用的后备。</div>
								</section>
							)}
						</>
					)}

					{info.sections
						.filter((s) => s.page === page)
						.map((s) => (
							<section key={s.id} className={card}>
								<h3 className="mb-1 text-base font-medium">{s.title}</h3>
								{s.help && <div className="mb-2 text-xs text-base-400">{s.help}</div>}
								{s.id === 'gem' && <GemPanel draft={draft} setValue={setValue} />}
								{s.id === 'llm' && (
									<div className="mt-3 mb-2">
										<ModelChains fields={s.fields} draft={draft} setValue={setValue} chains={info.chains} drawOn={!!draft['agent_tools.draw_memes']} />
									</div>
								)}
								<div className={`grid gap-x-6 ${s.wide || s.fields.length > 6 ? 'sm:grid-cols-2' : ''}`}>
									{s.fields.filter((f) => s.id !== 'llm' || !CHAIN_KEYS.has(f.key)).map((f) => {
										const name = id(s.id, f.key);
										return (
											<div key={f.key} className={`py-2 ${f.kind === 'text' || f.kind === 'lines' ? 'sm:col-span-2' : ''}`}>
												{f.kind === 'bool' ? (
													<label className="flex cursor-pointer items-start gap-3">
														<input type="checkbox" checked={!!draft[name]} onChange={(e) => setValue(name, e.currentTarget.checked)} className="mt-0.5 size-5 shrink-0" />
														<span>
															<span>
																{f.label}
																{f.restart ? ' ↻' : ''}
															</span>
															{f.help && <span className="mt-0.5 block text-xs text-base-400">{f.help}</span>}
														</span>
													</label>
												) : (
													<label className="flex flex-col gap-1">
														<span className="text-[13px] text-base-600 dark:text-base-300">
															{f.label}
															{f.restart ? ' ↻' : ''}
														</span>
														{f.kind === 'select' || f.kind === 'model' ? (
															<select className={inputCls} value={draft[name] ?? ''} onChange={(e) => setValue(name, e.currentTarget.value)}>
																{(f.options ?? []).map((o) => (
																	<option key={o} value={o}>
																		{f.option_labels?.[o] ?? (o || '（空）')}
																	</option>
																))}
															</select>
														) : f.kind === 'text' || f.kind === 'lines' ? (
															<textarea
																className={areaCls}
																rows={f.kind === 'text' ? 8 : 3}
																value={draft[name] ?? ''}
																onChange={(e) => setValue(name, e.currentTarget.value)}
															></textarea>
														) : f.kind === 'int' || f.kind === 'float' ? (
															<input
																type="number"
																step={f.kind === 'float' ? 'any' : '1'}
																min={f.min}
																max={f.max}
																className={inputCls}
																value={draft[name] ?? ''}
																onChange={(e) => setValue(name, e.currentTarget.value === '' ? '' : Number(e.currentTarget.value))}
															/>
														) : (
															<input className={inputCls} value={draft[name] ?? ''} onChange={(e) => setValue(name, e.currentTarget.value)} />
														)}
														{f.help && <span className="text-xs text-base-400">{f.help}</span>}
													</label>
												)}
											</div>
										);
									})}
								</div>
							</section>
						))}
					{page === 'initiative' && <div className="mb-4 text-xs text-base-400">逐个聊天允许不允许、每个聊天爱聊什么，在顶部「主动」页里设置。</div>}
					{page === 'wechat' && <div className="mb-4 text-xs text-base-400">微信客户端本身（启动、登录、虚拟屏幕、VNC）在顶部「微信」页。</div>}
					{page === 'blacklist' && <Blacklist />}

					<div className="sticky bottom-0 flex items-center gap-3 border-t border-base-100 bg-white/90 py-3 backdrop-blur dark:border-base-850 dark:bg-base-900/90">
						<button
							className="h-10 rounded-xl bg-base-900 px-5 font-medium text-white disabled:opacity-40 dark:bg-base-100 dark:text-base-900"
							disabled={!changes.length || saving}
							onClick={() => (goingLive ? setConfirmLive(true) : save())}
						>
							{saving ? '保存中…' : changes.length ? `保存 ${changes.length} 项改动` : '没有改动'}
						</button>
						{!!changes.length && (
							<>
								<button className="text-base-500 hover:underline" onClick={() => reset(info)}>
									撤销
								</button>
								<span className="text-xs text-base-400">改动在：{[...changedPages].map((p) => pages.find((x) => x.id === p)?.title).join('、')}</span>
							</>
						)}
						{!!info.problems?.length && (
							<button className="ml-auto truncate text-xs text-red-500 hover:underline" title={info.problems.join('\n')} onClick={() => setPage('models')}>
								{info.problems[0]}
								{info.problems.length > 1 ? ` 等 ${info.problems.length} 处` : ''}
							</button>
						)}
					</div>
				</div>
			</div>
		</>
	);
}

// Chats blacklisted from the chat page (「拉黑」): never answered, never read. Unblocking brings
// their earlier messages back.
function Blacklist() {
	const [chats, setChats] = useState<TwinBlocked[] | null>(null);
	const [busy, setBusy] = useState('');
	useEffect(() => {
		twin.blacklist().then((d) => setChats(d.chats), (e) => toast.error(errText(e)));
	}, []);
	const unblock = async (c: TwinBlocked) => {
		setBusy(`${c.channel}/${c.chat}`);
		try {
			const d = await twin.setBlocked({ channel: c.channel, chat: c.chat }, false);
			setChats(d.chats);
			toast.success(`已恢复「${c.title}」`);
			await refreshTwin();
		} catch (e) {
			toast.error(errText(e));
		} finally {
			setBusy('');
		}
	};
	return (
		<section className={card}>
			<h3 className="mb-1 text-base font-medium">黑名单</h3>
			<div className="mb-4 text-xs text-base-500">
				在聊天页点「拉黑」的对话：agent 不回、不看，新消息不记录，以前的记录也移出它能看到的范围。恢复后以前的记录会回来，拉黑期间的消息不会补上。
			</div>
			{chats === null ? (
				<div className="text-base-400">读取中…</div>
			) : chats.length ? (
				<div className="flex flex-col divide-y divide-base-100 dark:divide-base-850">
					{chats.map((c) => (
						<div key={`${c.channel}/${c.chat}`} className="flex items-center gap-3 py-2">
							<span className="rounded bg-base-100 px-1.5 text-[11px] text-base-500 dark:bg-base-850">{c.channel === 'wechat' ? '微信' : c.channel}</span>
							<span className="truncate">{c.title}</span>
							<span className="truncate text-xs text-base-400">{c.chat}</span>
							<span className="ml-auto shrink-0 text-xs text-base-400">{new Date(c.ts * 1000).toLocaleDateString()}</span>
							<button
								className="shrink-0 rounded-lg border border-base-200 px-2.5 py-1 hover:bg-base-100 disabled:opacity-50 dark:border-base-800 dark:hover:bg-base-850"
								disabled={busy === `${c.channel}/${c.chat}`}
								onClick={() => unblock(c)}
							>
								恢复
							</button>
						</div>
					))}
				</div>
			) : (
				<div className="text-base-400">没有拉黑的对话。</div>
			)}
		</section>
	);
}

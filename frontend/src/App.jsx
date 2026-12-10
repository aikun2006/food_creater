import React, { useEffect, useMemo, useRef, useState } from 'react';
import { createCase, getCase, confirmCase, reconfirmCase, updateStep, getHealth } from './api.js';

const AGENT_LABEL = {
  证物官: '证物官',
  主厨: '主厨',
  军师: '军师',
  管家: '管家',
  红队: '红队',
  主持人: '主持人'
};

const EMPTY_EVENTS = [];

function isCookedRice(name) {
  // 与后端的熟饭门禁匹配范围保持一致，新添或改名也能显示保存情况。
  return /(?<!生)米饭|炒饭|饭团|(?:隔夜|剩|熟)的?饭/u.test(name.trim());
}

function ItemForm({ item, onChange, onRemove, onStateChange }) {
  // 证物官候选行：显示可见依据与待确认问题（识别只是线索，资格由人工确认决定）
  const isCandidate = item.candidate_ref != null;
  return (
    <li className={`item-card ${item.state === 'discard' ? 'item-discard' : ''}`}>
      <div className="item-row">
        <div className="field field-name">
          <label htmlFor={`name-${item.id}`}>食材名称</label>
          <input id={`name-${item.id}`} value={item.name}
            placeholder={isCandidate && !item.name ? '名称待确认' : ''}
            onChange={(e) => onChange(item.id, { name: e.target.value })} />
        </div>
        <div className="field field-qty">
          <label htmlFor={`qty-${item.id}`}>数量</label>
          <input id={`qty-${item.id}`} type="number" min="0" step="0.1" value={item.qty}
            onChange={(e) => onChange(item.id, { qty: e.target.value === '' ? '' : Number(e.target.value) })} />
        </div>
        <div className="field field-unit">
          <label htmlFor={`unit-${item.id}`}>单位</label>
          <input id={`unit-${item.id}`} value={item.unit}
            onChange={(e) => onChange(item.id, { unit: e.target.value })} />
        </div>
        <div className="field field-expiry">
          <label htmlFor={`expiry-${item.id}`}>保质日期（可选）</label>
          <input id={`expiry-${item.id}`} type="date" value={item.expiry || ''}
            onChange={(e) => onChange(item.id, { expiry: e.target.value || null })} />
        </div>
        {isCookedRice(item.name) && (
          <div className="field field-rice-storage">
            <label htmlFor={`rice-storage-${item.id}`}>熟饭的保存情况</label>
            <select id={`rice-storage-${item.id}`} value={item.rice_storage ?? 'unknown'}
              onChange={(e) => onChange(item.id, { rice_storage: e.target.value })}>
              <option value="unknown">保存情况待核对</option>
              <option value="verified">已核实符合安全保存条件</option>
              <option value="unsafe">确认保存不当</option>
            </select>
          </div>
        )}
      </div>
      {isCandidate && (
        <div className="candidate-meta">
          {item.visible_evidence && <p className="muted small">可见依据：{item.visible_evidence}</p>}
          {item.basis && <p className="muted small">计数依据：{item.basis}</p>}
          {item.alternatives && item.alternatives.length > 0 && (
            <p className="muted small">也可能是：{item.alternatives.join('、')}</p>
          )}
          {item.questions && item.questions.length > 0 && (
            <ul className="candidate-questions">
              {item.questions.map((q, i) => (
                <li key={i}>{q.text}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      {item.safety_issue && <p className="muted small">上次会诊：{item.safety_issue.message}</p>}
      <div className="item-actions">
        <div className="state-toggle" role="group" aria-label={`「${item.name || '未命名食材'}」的处置状态`}>
          <button type="button" aria-pressed={item.state === 'usable'} className={item.state === 'usable' ? 'active' : ''} onClick={() => onStateChange(item.id, 'usable')}>可用</button>
          <button type="button" aria-pressed={item.state === 'discard'} className={item.state === 'discard' ? 'active' : ''} onClick={() => onStateChange(item.id, 'discard')}>弃用</button>
        </div>
        <button type="button" className="btn-ghost" onClick={() => onRemove(item.id)}>移除</button>
      </div>
    </li>
  );
}

export default function App() {
  const [mode, setMode] = useState('start'); // start | review | planned | insufficient | error
  const [health, setHealth] = useState(null);
  const [previewUrl, setPreviewUrl] = useState(null);
  const [file, setFile] = useState(null);
  const [items, setItems] = useState([]);
  const [caseData, setCaseData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [waited, setWaited] = useState(0);
  const [editing, setEditing] = useState(false); // 已确认案例的同案编辑态
  const [selectedDish, setSelectedDish] = useState(null); // 择一：null=主菜（verdict 顶层）
  const previewBlob = useRef(null);
  const verdict = caseData?.verdict;
  const events = caseData?.events ?? EMPTY_EVENTS;
  const recoveredSteps = caseData?.completed_steps ?? [];

  useEffect(() => {
    getHealth().then(setHealth).catch(() => setHealth(null));
  }, []);

  // 以完整快照为准，开案、确认、重算和刷新共用同一条路径。
  function applyCaseSnapshot(c) {
    setCaseData(c);
    setItems(c.items || []);
    setEditing(false); // 新快照退出编辑态
    setSelectedDish(null); // 新快照回到主菜（推荐方案）
    if (c.verdict && c.verdict.status === 'insufficient') {
      setMode('insufficient');
    } else if (c.verdict) {
      setMode('planned');
    } else {
      setMode('review');
    }
    if (c.id) {
      window.history.replaceState(null, '', `?case=${encodeURIComponent(c.id)}`);
    }
  }

  // 重进 ?case=<id> 恢复
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const cid = params.get('case');
    if (!cid) return undefined;
    let cancelled = false;
    setLoading(true);
    getCase(cid).then((c) => {
      if (!cancelled) applyCaseSnapshot(c);
    }).catch((e) => {
      if (cancelled) return;
      setError(`恢复案例失败：${e.message}`);
      setMode('error');
    }).finally(() => {
      if (!cancelled) setLoading(false);
    });
    return () => { cancelled = true; };
  }, []);

  // 显示本次实际等待时间。
  useEffect(() => {
    if (!loading) { setWaited(0); return undefined; }
    const timer = setInterval(() => setWaited((s) => s + 1), 1000);
    return () => clearInterval(timer);
  }, [loading]);

  const usableCount = useMemo(() => items.filter((i) => i.state === 'usable').length, [items]);
  const needReview = useMemo(() => items.some((i) => i.state === 'review'), [items]);
  const anyEmpty = useMemo(() => items.some((i) => !i.name.trim() || !Number(i.qty) || Number(i.qty) <= 0 || !i.unit.trim()), [items]);
  // Hooks 规则：所有 useMemo 必须在任何条件 return 之前调用（React #310）。
  // issueItemNames 原先定义在 mode==='error' 的 return 之后，
  // 分支切换时 hooks 数量变化导致整棵树卸载白屏。
  const issueItemNames = useMemo(() => {
    const byId = new Map(items.map((i) => [i.id, i.name]));
    return (issue) => (issue.item_ids || []).map((id) => byId.get(id) || id).join('、');
  }, [items]);

  function updateItem(id, patch) {
    setItems((prev) => prev.map((item) => {
      if (item.id !== id) return item;
      if (patch.name != null && patch.name.trim() !== item.name.trim()) {
        return { ...item, ...patch, rice_storage: 'unknown', safety_issue: undefined };
      }
      return { ...item, ...patch };
    }));
  }
  function removeItem(id) {
    setItems((prev) => prev.filter((i) => i.id !== id));
  }
  function setState(id, state) {
    setItems((prev) => prev.map((i) => (i.id === id ? { ...i, state } : i)));
  }
  function addItem() {
    const id = 'local-' + Date.now() + '-' + Math.random().toString(36).slice(2, 7);
    setItems((prev) => [...prev, { id, name: '', qty: 1, unit: '', state: 'usable', expiry: null }]);
  }

  function pickFile(e) {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    setFile(f);
    if (previewBlob.current) URL.revokeObjectURL(previewBlob.current);
    previewBlob.current = URL.createObjectURL(f);
    setPreviewUrl(previewBlob.current);
  }

  async function start(photo) {
    setLoading(true);
    setError(null);
    try {
      const c = await createCase(photo || null);
      applyCaseSnapshot(c);
    } catch (e) {
      setError(`创建案例失败：${e.message}`);
      setMode('error');
    } finally {
      setLoading(false);
    }
  }

  async function confirm() {
    if (!caseData) return;
    setLoading(true);
    setError(null);
    try {
      const c = await confirmCase(caseData.id, items);
      applyCaseSnapshot(c);
    } catch (e) {
      setError(`确认失败：${e.message}`);
      // 技术错误时保留正在编辑的清单，供原案重试
    } finally {
      setLoading(false);
    }
  }

  async function toggleStep(n, currentlyDone) {
    if (!caseData) return;
    if (currentlyDone) return; // 首轮：不撤销（后端契约只记录 done_at）
    try {
      const c = await updateStep(caseData.id, n, { done_at: new Date().toISOString() });
      setCaseData((previous) => {
        if (!previous || previous.id !== c.id || previous.version !== caseData.version || c.version !== caseData.version) {
          return previous;
        }
        const completed = new Set([...(previous.completed_steps || []), ...(c.completed_steps || [])]);
        return { ...previous, completed_steps: [...completed] };
      });
    } catch (e) {
      setError(`更新时序失败：${e.message}`);
    }
  }

  // 同案重算：基于当前版本提交修订清单；409 版本冲突提示刷新
  async function reconfirm() {
    if (!caseData) return;
    setLoading(true);
    setError(null);
    try {
      const c = await reconfirmCase(caseData.id, items, caseData.version);
      applyCaseSnapshot(c);
    } catch (e) {
      if (e.status === 409) {
        setError(`${e.message} 点击「重新载入」获取最新清单。`);
      } else {
        setError(`重算失败：${e.message}`);
        // 技术错误保留原结果与编辑中的清单，供重试
      }
    } finally {
      setLoading(false);
    }
  }

  // 重新载入最新快照（版本冲突后使用）
  async function reloadCase() {
    if (!caseData) return;
    setLoading(true);
    try {
      const c = await getCase(caseData.id);
      applyCaseSnapshot(c);
      setError(null);
    } catch (e) {
      setError(`重新载入失败：${e.message}`);
    } finally {
      setLoading(false);
    }
  }

  function editCase() {
    // 门禁排除的行原本被标为可用，重算时让服务端按补录后的事实重新判断。
    setItems((caseData.items || []).map((item) => (
      item.safety_issue ? { ...item, state: 'usable' } : item
    )));
    setEditing(true);
  }

  function reset() {
    setCaseData(null);
    setItems([]);
    setEditing(false);
    setSelectedDish(null);
    setMode('start');
    setError(null);
    setFile(null);
    if (previewBlob.current) { URL.revokeObjectURL(previewBlob.current); previewBlob.current = null; }
    setPreviewUrl(null);
    window.history.replaceState(null, '', window.location.pathname);
  }

  const groupedEvents = useMemo(() => {
    const byRound = new Map();
    for (const ev of events) {
      if (!byRound.has(ev.round)) byRound.set(ev.round, []);
      byRound.get(ev.round).push(ev);
    }
    return [...byRound.entries()].sort((a, b) => a[0] - b[0]);
  }, [events]);

  const provider = caseData?.mode ?? health?.mode;
  const modeLabel = provider === 'agentarts' ? 'AgentArts 会诊' : provider === 'demo' ? '本地演示' : '';
  const header = (
    <header className="header">
      <span className="brand-name">料理劫案现场</span>
      {modeLabel && <span className="header-sub">{modeLabel}</span>}
    </header>
  );

  if (mode === 'start') {
    return (
      <div className="shell">
        {header}
        <main className="start-main">
          <section className="start-operate">
            <h1>冰箱里还剩什么？</h1>
            <p className="start-lede">拍一张食材照，照着照片填好清单。</p>
            <div className="start-actions">
              <label className="btn-primary photo-action">
                拍照或选图
                <input className="photo-file" type="file" accept="image/jpeg,image/png,image/webp" onChange={pickFile} />
              </label>
            </div>
            {previewUrl && (
              <figure className="preview">
                <img src={previewUrl} alt="已选食材照片" />
                <figcaption>照片在本机预览。</figcaption>
              </figure>
            )}
            {file && <button type="button" className="btn-primary" disabled={loading} onClick={() => start(file)}>核对这张照片</button>}
            {loading && <p className="status" role="status">正在打开食材清单…</p>}
            {error && <p className="error" role="alert">{error}</p>}
          </section>
          <section className="start-sample" aria-label="示例清单">
            <h2>示例清单</h2>
            <dl className="sample-items">
              <div><dt>鸡蛋</dt><dd>3 个</dd></div>
              <div><dt>番茄</dt><dd>2 个</dd></div>
              <div><dt>隔夜米饭</dt><dd>300 克</dd></div>
            </dl>
            <button type="button" className="btn-secondary" disabled={loading} onClick={() => start(null)}>用示例试试</button>
          </section>
        </main>
      </div>
    );
  }

  if (mode === 'error') {
    return (
      <div className="shell">
        {header}
        <main className="start-main">
          <section className="start-operate">
            <h1>清单没打开</h1>
            <p className="error" role="alert">{error}</p>
            <button type="button" className="btn-primary" onClick={reset}>重新开始</button>
          </section>
        </main>
      </div>
    );
  }

  const inReview = mode === 'review' || editing; // 编辑态复用核对表单（同案重算）
  const draft = caseData?.draft;

  // 待核对（needs_review）：显示关联食材与具体问题
  const issues = verdict?.issues || [];
  const unlistedSafetyItems = (caseData?.items ?? []).filter((item) => (
    item.safety_issue && !issues.some((issue) => (
      issue.code === item.safety_issue.code && issue.item_ids?.includes(item.id)
    ))
  ));

  return (
    <div className="shell">
      {header}
      {error && <p className="error banner" role="alert">{error} <button type="button" className="btn-ghost" onClick={() => setError(null)}>关闭</button></p>}
      {loading && <p className="status banner">请求中……</p>}

      <main className="layout">
        <section className="pane pane-left" aria-label="食材与做饭计划">
          {inReview && (
            <>
              <h1 className="pane-title">核对食材</h1>
              {caseData?.source === 'photo' && previewUrl && (
                <figure className="preview small">
                  <img src={previewUrl} alt="食材照片预览" />
                </figure>
              )}
              <p className="muted small">刷新可恢复上次保存的清单，未提交的修改会丢失。
                {caseData?.source === 'photo' && ' 照片预览只在选图的页面保留。'}
              </p>
              {caseData?.source === 'photo' && !draft && <p className="muted">照着照片添加食材，再选可用或弃用。</p>}
              {caseData?.source === 'photo' && draft && (
                <div className="draft-note">
                  {draft.status === 'ready_for_review' ? (
                    <p className="muted">证物官识别到 {draft.items.length} 项候选，请逐项核对名称、数量和单位，再选可用或弃用。识别只是线索，以你确认为准。</p>
                  ) : draft.status === 'no_evidence' ? (
                    <p className="muted">证物官没有识别到可核对的食材。可以照着照片手动添加。</p>
                  ) : (
                    <p className="muted">{draft.note || '证物官暂不可用，请照着照片手动添加食材。'}</p>
                  )}
                  {draft.limitations && draft.limitations.length > 0 && (
                    <p className="muted small">识别限制：{draft.limitations.join('；')}</p>
                  )}
                  {draft.duplicates && draft.duplicates.length > 0 && (
                    <ul className="draft-duplicates">
                      {draft.duplicates.map((d, i) => (
                        <li key={i}>疑似重复：{d.candidate_refs.join('、')}{d.reason ? `（${d.reason}）` : ''}，请人工决定是否合并。</li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
              <ul className="item-list">
                {items.map((item) => (
                  <ItemForm key={item.id} item={item} onChange={updateItem} onRemove={removeItem} onStateChange={setState} />
                ))}
              </ul>
              <div className="item-footer">
                <button type="button" className="btn-secondary" onClick={addItem}>添加食材</button>
                {items.length > 0 && <span className="muted small">{items.length} 项，{usableCount} 项标为可用</span>}
              </div>
              <div className="confirm-block">
                {needReview && <p className="muted small">给每项食材选「可用」或「弃用」。</p>}
                {anyEmpty && <p className="muted small">请补齐名称、数量和单位。</p>}
                {provider === 'agentarts' && <p className="muted small">只将确认可用的食材清单发给 AgentArts。</p>}
                {editing ? (
                  <>
                    <p className="muted small">同案重算：旧步骤进度不会迁移到新菜谱。</p>
                    <button type="button" className="btn-primary" disabled={needReview || anyEmpty || items.length === 0 || loading} onClick={reconfirm}>
                      {loading ? (waited > 0 ? `正在重新会诊…（已等待 ${waited} 秒）` : '正在重新安排做法…') : '重新会诊'}
                    </button>
                    <button type="button" className="btn-ghost" disabled={loading} onClick={reloadCase}>取消编辑并重新载入</button>
                  </>
                ) : (
                  <button type="button" className="btn-primary" disabled={needReview || anyEmpty || items.length === 0 || loading} onClick={confirm}>
                    {loading ? (waited > 0 ? `正在会诊…（已等待 ${waited} 秒）` : '正在安排做法…') : '生成做饭计划'}
                  </button>
                )}
              </div>
            </>
          )}

          {verdict && verdict.status === 'insufficient' && (
            <div className="insufficient">
              <h3>{verdict.needs_review ? '需要补充信息' : '食材不足'}</h3>
              <p>{verdict.note || '现有食材拼不出一道菜。'}</p>
              {issues.length > 0 && (
                <ul className="issues">
                  {issues.map((issue, i) => (
                    <li key={i}>
                      <strong>{issue.code || '待核对'}</strong>
                      {issueItemNames(issue) && <>（{issueItemNames(issue)}）</>}
                      {issue.detail ? <> — {issue.detail}</> : null}
                    </li>
                  ))}
                </ul>
              )}
              {verdict.needs_review && (
                <p className="muted small">补齐上述信息后，点「编辑并重算」在同一案例里带上补充事实重新会诊。</p>
              )}
              <button type="button" className="btn-secondary" disabled={loading || editing} onClick={editCase}>
                编辑并重算
              </button>
            </div>
          )}

          {verdict && verdict.status === 'ready' && (() => {
            // 择一：主菜（verdict 顶层）或选中的候选；两道是替代方案，不能同时做
            const candidates = (verdict.dishes || []).filter((d) => d && d.title && d.title !== verdict.title);
            const activeDish = selectedDish != null ? (candidates.find((d) => d.title === selectedDish) || null) : null;
            const dish = activeDish || {
              title: verdict.title,
              duration_min: verdict.duration_min,
              servings: verdict.servings,
              used_items: verdict.used_items,
              steps: verdict.steps,
              risks: verdict.risks || [],
              note: verdict.note,
              kind: null,
              innovation: null,
            };
            const isMain = activeDish === null;
            return (
              <div className="verdict-plan">
                {!isMain && <p className="muted small">已选择候选菜谱（与推荐方案二选一）。</p>}
                <h1 className="dish-title">{dish.title}</h1>
                {dish.kind === 'creative' && dish.innovation && (
                  <div className="innovation-note">
                    <p className="muted small">
                      创新做法：{dish.innovation.techniques.join(' + ')}。{dish.innovation.method}
                      {dish.innovation.effect ? <> 预期：{dish.innovation.effect}</> : null}
                    </p>
                  </div>
                )}
                <p className="muted small">
                  {dish.duration_min != null && <>用时约 {dish.duration_min} 分钟 · </>}
                  {dish.servings != null && <>约 {dish.servings} 人份 · </>}
                  {isMain && verdict.purchase_count != null && <>{verdict.purchase_count === 0 ? '无需补购' : `补购 ${verdict.purchase_count} 项`}</>}
                </p>
                {dish.used_items.length > 0 && (
                  <ul className="used-items">
                    {dish.used_items.map((u) => (
                      <li key={u.id}>{u.name} · {u.qty}{u.unit}</li>
                    ))}
                  </ul>
                )}
                <h2>做法</h2>
                <ol className="steps">
                  {dish.steps.map((s) => {
                    // 勾选进度绑定推荐方案的步骤编号；候选菜谱的编号与之无关，禁用勾选
                    const done = isMain && recoveredSteps.includes(s.n);
                    return (
                      <li key={s.n} className={done ? 'step done' : 'step'}>
                        <label>
                          <input type="checkbox" checked={done} disabled={!isMain || loading || editing}
                            onChange={() => toggleStep(s.n, done)} />
                          <span className="step-title">第 {s.n} 步 · {s.title}（{s.minutes} 分钟）</span>
                        </label>
                        <p className="step-detail">{s.detail}</p>
                      </li>
                    );
                  })}
                </ol>
                {candidates.length > 0 && (
                  <>
                    <h2>{isMain ? '其他候选' : '菜谱选择'}</h2>
                    <p className="muted small">候选与推荐方案共用同一份库存，做哪道由你选。</p>
                    <div className="dish-cards">
                      {isMain && (
                        <article className="dish-card selected">
                          <h3>{verdict.title}</h3>
                          <p className="muted small">推荐方案 · 当前展示</p>
                        </article>
                      )}
                      {candidates.map((d) => (
                        <article key={d.title} className={`dish-card ${!isMain && d.title === selectedDish ? 'selected' : ''}`}>
                          <h3>{d.title}</h3>
                          <p className="muted small">
                            {d.kind === 'creative' ? '创新菜 · ' : ''}
                            {d.duration_min != null && <>约 {d.duration_min} 分钟 · </>}
                            {d.servings != null && <>约 {d.servings} 人份</>}
                          </p>
                          {d.used_items.length > 0 && (
                            <ul className="used-items">
                              {d.used_items.map((u) => (
                                <li key={u.id}>{u.name} · {u.qty}{u.unit}</li>
                              ))}
                            </ul>
                          )}
                          <ol className="steps">
                            {d.steps.map((s) => (
                              <li key={s.n} className="step">
                                <span className="step-title">第 {s.n} 步 · {s.title}（{s.minutes} 分钟）</span>
                                <p className="step-detail">{s.detail}</p>
                              </li>
                            ))}
                          </ol>
                          {d.risks && d.risks.length > 0 && (
                            <ul className="risks">
                              {d.risks.map((r, i) => (
                                <li key={i}>
                                  <strong>{r.risk}</strong>
                                  {r.remedy ? <> — {r.remedy}</> : null}
                                </li>
                              ))}
                            </ul>
                          )}
                          <button type="button" className="btn-secondary" disabled={loading}
                            onClick={() => setSelectedDish(isMain ? d.title : null)}>
                            {isMain ? '做这道' : '换回推荐方案'}
                          </button>
                        </article>
                      ))}
                    </div>
                  </>
                )}
                {isMain && verdict.risks && verdict.risks.length > 0 && (
                  <>
                    <h2>风险与补救</h2>
                    <ul className="risks">
                      {verdict.risks.map((r, i) => (
                        <li key={i}>
                          <strong>{r.risk}</strong>
                          {r.remedy ? <> — {r.remedy}</> : null}
                        </li>
                      ))}
                    </ul>
                  </>
                )}
                {dish.note && <p className="muted small">{dish.note}</p>}
                <button type="button" className="btn-secondary" disabled={loading || editing} onClick={editCase}>
                  编辑并重算
                </button>
              </div>
            );
          })()}

          {!inReview && unlistedSafetyItems.length > 0 && (
            <section className="safety-summary">
              <h2 className="pane-title">本次排除的食材</h2>
              <ul className="issues">
                {unlistedSafetyItems.map((item) => (
                  <li key={item.id}>
                    <strong>{item.name}</strong> · {item.safety_issue.message}
                  </li>
                ))}
              </ul>
            </section>
          )}
          <button type="button" className="btn-ghost reset" disabled={loading} onClick={reset}>换一组食材</button>
        </section>

        <section className="pane pane-right" aria-label="会诊记录">
          <h2 className="pane-title">会诊记录</h2>
          {events.length > 0 && provider === 'demo' && (
            <p className="muted small">以下角色记录由本地演示规则生成。</p>
          )}
          {events.length > 0 && provider === 'agentarts' && (
            <p className="muted small">{events.every((event) => event.source === 'summary')
              ? '工作流未返回角色记录，以下为系统摘要。'
              : '以下为 AgentArts 工作流返回的会诊记录。'}</p>
          )}
          {events.length === 0 && (
            <p className="muted">{verdict ? '暂无记录。' : '会诊结束后可查看。'}</p>
          )}
          <div className="log">
            {groupedEvents.map(([round, evs]) => (
              <div key={round} className="round">
                <p className="round-label">第 {round} 轮</p>
                {evs.map((ev, i) => (
                  <blockquote key={i} className={`speak agent-${ev.agent}`}>
                    <cite>{AGENT_LABEL[ev.agent] || ev.agent}</cite>
                    <p>{ev.text}</p>
                  </blockquote>
                ))}
              </div>
            ))}
          </div>
        </section>
      </main>
    </div>
  );
}

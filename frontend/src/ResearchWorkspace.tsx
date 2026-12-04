import { useEffect, useRef, useState } from 'react';
import { api, errorMessage } from './researchApi';
import { Icon } from './Brand';
import TaskEvents from './TaskEvents';
import './research-workspace.css';

// Display/polling configuration; no inference is triggered by viewing a task.
const POLL_MS = 3000;
const SOURCE_LIMIT = 20;
type Source = {
  id: string;
  title: string;
  native_parse_id?: string;
  active_parse_id?: string;
  can_query_local?: boolean;
};
type Evidence = { id: string; page: number; text: string; version_id: string };
type Body = {
  title: string;
  summary: string;
  claims: { label: string; text: string; status: string; evidence_ids: string[] }[];
  sections?: { title: string; content: string; evidence_ids: string[] }[];
  risks: string[];
  unresolved: string[];
  nodes: { id: string; label: string; origin: string }[];
  verdict: string;
  issues: string[];
};
type Artifact = {
  id: string;
  node_id: string;
  kind: string;
  review: string;
  body: Body;
  sources: Evidence[];
};
type ResearchRun = {
  id: string;
  session_id: string;
  session_revision: number;
  predecessor_id?: string;
  created_at?: string;
  goal: string;
  state: string;
  status: string;
  constraints?: { resource_requirements?: string };
  sources?: { version_id: string; title: string }[];
  error: { reason?: string };
  model_used: number;
  tool_used: number;
  policy: { model_limit: number; tool_limit: number };
  nodes: {
    id: string;
    key: string;
    capability: string;
    role: string;
    status: string;
    dependencies: string[];
  }[];
  artifacts: Artifact[];
  calls: { id: string; kind: string; name: string; status: string; usage: Record<string, unknown> }[];
};
type History = Pick<ResearchRun, 'id' | 'goal' | 'state' | 'session_id' | 'created_at'>;
type Memory = {
  id: string;
  subject: string;
  revision: number;
  active: boolean;
  source_valid: boolean;
  body: { text: string };
};
type Tab = 'results' | 'evidence' | 'execution';
const labels: Record<string, string> = {
  queued: '排队中',
  running: '研究进行中',
  waiting_children: '研究进行中',
  waiting_review: '待修改',
  waiting_input: '需要补充说明',
  needs_reconciliation: '调用待核对',
  succeeded: '已完成',
  partially_succeeded: '部分完成',
  cancelled: '已取消',
  failed: '未完成',
  pending: '待执行',
  researcher: '研究员',
  analyst: '分析设计',
  reviewer: '审阅员',
  supervisor: '研究主管',
  supported: '通过本次审阅',
  unreviewed: '待审阅',
  draft: '研究草稿',
  needs_revision: '需修订',
  insufficient: '证据不足',
  scoped_review_passed: '已审阅',
  superseded_draft: '历史草稿',
};
const kinds: Record<string, string> = {
  paper_profile: '论文档案',
  comparison: '方法比较',
  proposal: '融合方案',
  hypotheses: '研究方向',
  experiment_plan: '实验计划',
  reproduction_plan: '复现清单',
  architecture: '综合架构',
  report: '综述报告',
  review: '审阅意见',
  evidence_answer: '研究结论',
};
const capabilityKinds: Record<string, string> = {
  'paper.profile': 'paper_profile',
  'analysis.compare': 'comparison',
  'design.synthesize': 'proposal',
  'design.hypotheses': 'hypotheses',
  'design.experiments': 'experiment_plan',
  'design.reproduce': 'reproduction_plan',
  'diagram.architecture': 'architecture',
  'writing.report': 'report',
  'review.audit': 'review',
  'evidence.answer': 'evidence_answer',
};
const examples = [
  ['文献综述', '比较这些论文的核心方法、实验条件与争议，写一份带来源的文献综述。'],
  ['方法融合', '筛选适合低资源部署的方法，提出融合方案，生成训练与推理架构，再给出复现检查清单。'],
  ['研究方向', '从这些论文的局限提出可验证的研究假设，设计基线、消融实验和否证条件。'],
  ['复现计划', '整理这些论文的实验条件、依赖与资源要求，生成复现清单，并标出待确认的条件。'],
];
const terminal = new Set(['succeeded', 'partially_succeeded', 'cancelled', 'failed']);
const activeStates = new Set(['queued', 'running', 'waiting_children']);
const reasonText: Record<string, string> = {
  review_requires_revision: '审阅发现需要修正的内容。请查看审阅意见，在下方说明修改要求，生成新版本。',
  output_contract_unresolved: '部分结果未满足格式或引用要求。已有内容已保存，可以补充说明后继续。',
  budget_exhausted: '本次研究已达到执行上限，已有成果已保存。可以缩小范围后新建研究。',
  needs_reconciliation: '一次调用的结果尚待核对，任务已暂停，系统不会重复发送。',
  execution_requires_review: '执行遇到异常，已有成果和记录已保存。请查看执行记录，核对后再继续。',
  source_unavailable: '部分来源暂不可用，请先到文献库核对资料。',
  human_wait_expired: '等待补充说明已超时，已有成果已保留。可通过反馈发起新版本。',
  superseded_by_feedback: '已根据反馈创建后续研究，本次成果保留为历史版本。',
};
const ready = (s: Source) => !!(s.native_parse_id || s.active_parse_id);
const dateLabel = (value?: string) =>
  value
    ? new Intl.DateTimeFormat('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      }).format(new Date(value))
    : '';

// Render only plain text and Markdown tables; never inject model-provided HTML.
function ResearchText({ text }: { text: string }) {
  const lines = text.split('\n');
  const blocks: React.ReactNode[] = [];
  for (let i = 0; i < lines.length;) {
    if (lines[i].includes('|') && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1] ?? '')) {
      const cells = (line: string) =>
        line
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((s) => s.trim());
      const headers = cells(lines[i]);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].includes('|')) rows.push(cells(lines[i++]));
      blocks.push(
        <div className="rw-table-wrap" tabIndex={0} role="region" aria-label="方法比较表，可横向滚动" key={i}>
          <table>
            <thead>
              <tr>
                {headers.map((h, n) => (
                  <th key={n} scope="col">
                    {h}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, n) => (
                <tr key={n}>
                  {headers.map((_, c) => (
                    <td key={c}>{r[c] ?? ''}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
    } else {
      const paragraph: string[] = [lines[i++]];
      while (i < lines.length && !(lines[i].includes('|') && /^\s*\|?\s*:?-{3,}/.test(lines[i + 1] ?? '')))
        paragraph.push(lines[i++]);
      blocks.push(
        <p className="rw-prose" key={i}>
          {paragraph.join('\n')}
        </p>,
      );
    }
  }
  return <>{blocks}</>;
}

export default function ResearchWorkspace({
  project,
  role,
  initialRun,
  onRead,
  onLibrary,
  onRunChange,
}: {
  project: string;
  role: string;
  initialRun?: string;
  onRead: (id: string) => void;
  onLibrary?: () => void;
  onRunChange?: (id?: string) => void;
}) {
  const [sources, setSources] = useState<Source[]>([]),
    [selected, setSelected] = useState<string[]>([]),
    [goal, setGoal] = useState(''),
    [resource, setResource] = useState('');
  const [run, setRun] = useState<ResearchRun | null>(null),
    [history, setHistory] = useState<History[]>([]),
    [active, setActive] = useState(initialRun ?? '');
  const [session, setSession] = useState<{ id: string; revision: number } | null>(null),
    [feedback, setFeedback] = useState(''),
    [busy, setBusy] = useState(false),
    [error, setError] = useState('');
  const [memories, setMemories] = useState<Memory[]>([]),
    [note, setNote] = useState(''),
    [confirmed, setConfirmed] = useState(false);
  const [tab, setTab] = useState<Tab>('results'),
    [loading, setLoading] = useState(true),
    [detailLoading, setDetailLoading] = useState(false),
    [pickerOpen, setPickerOpen] = useState(false),
    [draftSelection, setDraftSelection] = useState<string[]>([]),
    [search, setSearch] = useState(''),
    [expandedHistory, setExpandedHistory] = useState(false),
    [evidenceFocus, setEvidenceFocus] = useState(''),
    [refreshKey, setRefreshKey] = useState(0);
  const dialog = useRef<HTMLDialogElement>(null),
    historyRef = useRef<HTMLElement>(null),
    feedbackRef = useRef<HTMLTextAreaElement>(null),
    pickerTrigger = useRef<HTMLElement | null>(null),
    generation = useRef(0),
    pendingKeys = useRef(new Map<string, string>());
  const canWrite = role === 'researcher';
  async function load(epoch = generation.current) {
    const [docs, runs, notes] = await Promise.all([
      api(`/research/projects/${project}/documents`),
      api(`/agent/projects/${project}/runs`),
      api(`/agent/projects/${project}/memories`),
    ]);
    if (epoch !== generation.current) return;
    setSources(docs);
    setHistory(runs);
    setMemories(notes);
  }
  useEffect(() => {
    const epoch = ++generation.current;
    setRun(null);
    setSession(null);
    setActive(initialRun ?? '');
    setSelected([]);
    setGoal('');
    setResource('');
    setFeedback('');
    setError('');
    setSources([]);
    setHistory([]);
    setMemories([]);
    setLoading(true);
    pendingKeys.current.clear();
    void load(epoch)
      .catch((e) => {
        if (epoch === generation.current) setError(errorMessage(e));
      })
      .finally(() => {
        if (epoch === generation.current) setLoading(false);
      });
    return () => {
      generation.current++;
    };
  }, [project]);
  useEffect(() => {
    setActive(initialRun ?? '');
  }, [initialRun]);
  useEffect(() => {
    if (!active) {
      setRun(null);
      setDetailLoading(false);
      return;
    }
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    setRun(null);
    setDetailLoading(true);
    setEvidenceFocus('');
    const refresh = async () => {
      try {
        const value: ResearchRun = await api(`/agent/runs/${active}`);
        if (stopped) return;
        setRun(value);
        setSession({ id: value.session_id, revision: value.session_revision });
        setDetailLoading(false);
        if (activeStates.has(value.state)) timer = setTimeout(refresh, POLL_MS);
        else void load().catch(() => {});
      } catch (e) {
        if (!stopped) {
          setError(errorMessage(e));
          setDetailLoading(false);
        }
      }
    };
    void refresh();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [active, project, refreshKey]);
  useEffect(() => {
    if (pickerOpen) {
      pickerTrigger.current = document.activeElement as HTMLElement;
      dialog.current?.showModal();
    } else if (dialog.current?.open) {
      dialog.current.close();
      pickerTrigger.current?.focus();
    }
  }, [pickerOpen]);
  useEffect(() => {
    if (tab === 'evidence' && evidenceFocus)
      document.getElementById('rw-evidence-' + evidenceFocus)?.focus({ preventScroll: false });
  }, [tab, evidenceFocus]);
  async function mutate(path: string, body: unknown) {
    const payload = JSON.stringify(body),
      signature = path + payload;
    const key = pendingKeys.current.get(signature) ?? crypto.randomUUID();
    pendingKeys.current.set(signature, key);
    const result = await api(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
      body: payload,
    });
    pendingKeys.current.delete(signature);
    return result;
  }
  async function action(fn: () => Promise<void>) {
    setBusy(true);
    setError('');
    try {
      await fn();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }
  function openRun(id?: string) {
    setError('');
    setFeedback('');
    setTab('results');
    setActive(id ?? '');
    onRunChange?.(id);
    window.scrollTo({ top: 0, behavior: 'instant' });
  }
  function newResearch() {
    setSession(null);
    setGoal('');
    setSelected([]);
    setResource('');
    openRun();
  }
  async function submit() {
    await action(async () => {
      let current = session;
      if (!current) {
        const s = await mutate('/agent/sessions', { project_id: project });
        current = { id: s.id, revision: s.revision };
        setSession(current);
      }
      const r = await mutate('/agent/runs', {
        project_id: project,
        session_id: current.id,
        expected_revision: current.revision,
        goal: goal.trim(),
        version_ids: selected,
        constraints: resource.trim() ? { resource_requirements: resource.trim() } : {},
      });
      setSession({ id: r.session_id, revision: r.session_revision });
      openRun(r.id);
      void load().catch(() => {});
    });
  }
  async function revise() {
    if (!run) return;
    await action(async () => {
      const r = await mutate(`/agent/runs/${run.id}/feedback`, { text: feedback.trim() });
      openRun(r.id);
      void load().catch(() => {});
    });
  }
  async function clarify() {
    if (!run) return;
    await action(async () => {
      await mutate(`/agent/runs/${run.id}/resume`, { answer: feedback.trim() });
      setFeedback('');
      setRefreshKey((k) => k + 1);
    });
  }
  const evidence = [
    ...new Map((run?.artifacts ?? []).flatMap((a) => a.sources).map((e) => [e.id, e])).values(),
  ];
  const evidenceNumbers = new Map(evidence.map((e, i) => [e.id, i + 1]));
  function citations(ids: string[]) {
    return (
      <span className="rw-citations">
        {ids
          .filter((id) => evidenceNumbers.has(id))
          .map((id) => (
            <button
              key={id}
              type="button"
              aria-label={`查看证据 ${evidenceNumbers.get(id)}`}
              onClick={() => {
                setTab('evidence');
                setEvidenceFocus(id);
              }}
            >
              [{evidenceNumbers.get(id)}]
            </button>
          ))}
      </span>
    );
  }
  const primaryArtifacts = run?.artifacts.filter((a) => !['paper_profile', 'review'].includes(a.kind)) ?? [];
  const selectedSources = sources.filter((s) => selected.includes(s.id));
  const canRevise =
    run && (terminal.has(run.state) || ['waiting_review', 'waiting_input'].includes(run.state));
  const revisionNumber = run
    ? history.filter(
        (h) =>
          h.session_id === run.session_id &&
          (!h.created_at || !run.created_at || h.created_at <= run.created_at),
      ).length || 1
    : 1;
  const visibleHistory = expandedHistory ? history : history.slice(0, 5);
  const stages = [
    { title: '理解资料', match: (n: ResearchRun['nodes'][number]) => n.role === 'researcher' },
    {
      title: '比较分析',
      match: (n: ResearchRun['nodes'][number]) =>
        ['analysis.compare', 'writing.report'].includes(n.capability),
    },
    {
      title: '方案设计',
      match: (n: ResearchRun['nodes'][number]) =>
        n.capability.startsWith('design.') || n.capability === 'diagram.architecture',
    },
    { title: '审阅成果', match: (n: ResearchRun['nodes'][number]) => n.role === 'reviewer' },
  ];
  function artifactView(a: Artifact) {
    return (
      <section className="rw-artifact" key={a.id} aria-label={kinds[a.kind] ?? '研究产物'}>
        <div className="rw-artifact-heading">
          <h2>{kinds[a.kind] ?? '研究成果'}</h2>
          <span className="rw-muted">{labels[a.review] ?? '研究草稿'}</span>
        </div>
        <h3>{a.body.title}</h3>
        <ResearchText text={a.body.summary} />
        {a.body.sections?.map((s, i) => (
          <section key={i}>
            <h3>{s.title}</h3>
            <ResearchText text={s.content} />
            {citations(s.evidence_ids)}
          </section>
        ))}
        {a.body.claims.map((c, i) => (
          <div className="rw-claim" key={i}>
            <h3>
              {c.label}
              <span className="rw-claim-label">
                {
                  (
                    {
                      source: '来源事实',
                      interpretation: '分析解释',
                      hypothesis: '待验证假设',
                      unknown: '待确认',
                    } as Record<string, string>
                  )[c.status]
                }
              </span>
            </h3>
            <ResearchText text={c.text} />
            {citations(c.evidence_ids)}
          </div>
        ))}
        {!!a.body.nodes.length && (
          <>
            <div className="rw-diagrams">
              {(['training', 'inference'] as const).map((phase) => (
                <figure key={phase}>
                  <figcaption>{phase === 'training' ? '训练架构' : '推理架构'}</figcaption>
                  <img
                    loading="lazy"
                    src={`/api/v1/agent/artifacts/${a.id}/export?format=svg&phase=${phase}`}
                    alt={phase === 'training' ? '训练模块与数据流' : '推理模块与数据流'}
                  />
                </figure>
              ))}
            </div>
            <div className="rw-download-links">
              {['svg', 'png', 'mmd', 'json'].map((format) => (
                <a key={format} href={`/api/v1/agent/artifacts/${a.id}/export?format=${format}`}>
                  下载 {format.toUpperCase()}
                </a>
              ))}
            </div>
            <p className="rw-muted">图内区分原论文内容、工程适配与待验证假设。</p>
          </>
        )}
        {[
          ['风险与取舍', a.body.risks],
          ['待确认', a.body.unresolved],
          ['审阅意见', a.body.issues],
        ].map(
          ([title, items]) =>
            (items as string[]).length > 0 && (
              <section key={title as string}>
                <h3>{title as string}</h3>
                <ul>
                  {(items as string[]).map((s, i) => (
                    <li key={i}>{s}</li>
                  ))}
                </ul>
              </section>
            ),
        )}
        {!!a.sources.length && (
          <details className="rw-inline-evidence">
            <summary>查看原文证据 · {a.sources.length} 条</summary>
            {a.sources.map((e) => (
              <blockquote key={e.id}>
                <p>{e.text}</p>
                <div>
                  <span>
                    证据 [{evidenceNumbers.get(e.id)}] · 第 {e.page} 页
                  </span>
                  <button type="button" onClick={() => onRead(e.version_id)}>
                    打开原文 <Icon name="source" size={14} />
                  </button>
                </div>
              </blockquote>
            ))}
          </details>
        )}
        <a className="rw-download" href={`/api/v1/agent/artifacts/${a.id}/export?format=md`}>
          下载含来源的 Markdown <Icon name="arrow" size={15} />
        </a>
      </section>
    );
  }
  return (
    <div className="research-workbench">
      {error && (
        <div className="rw-notice rw-error" role="alert">
          <p>{error}</p>
          <button
            type="button"
            onClick={() => {
              setError('');
              if (active) setRefreshKey((k) => k + 1);
              else {
                setLoading(true);
                void load()
                  .catch((e) => setError(errorMessage(e)))
                  .finally(() => setLoading(false));
              }
            }}
          >
            重新读取
          </button>
        </div>
      )}
      {!active ? (
        <>
          <header className="rw-heading">
            <div>
              <h1>研究工作台</h1>
              <p>选好文献，描述你想解决的问题。</p>
            </div>
            <button
              className="rw-secondary"
              type="button"
              onClick={() => {
                setExpandedHistory(true);
                historyRef.current?.scrollIntoView({ behavior: 'instant', block: 'start' });
                historyRef.current?.focus({ preventScroll: true });
              }}
            >
              <Icon name="clock" size={17} />
              历史研究
            </button>
          </header>
          <form
            className="rw-composer"
            onSubmit={(e) => {
              e.preventDefault();
              if (!busy && canWrite && goal.trim() && selected.length) void submit();
            }}
          >
            <label className="rw-goal-label" htmlFor="research-goal">
              这次想研究什么？
            </label>
            <textarea
              id="research-goal"
              value={goal}
              maxLength={3000}
              rows={3}
              onChange={(e) => setGoal(e.target.value)}
              placeholder="例如：比较这些论文的方法与局限，整理一份有引用的综述，并给出值得验证的研究方向。"
              required
            />
            <div className="rw-examples" aria-label="填入研究目标示例">
              {examples.map(([name, text]) => (
                <button key={name} type="button" onClick={() => setGoal(text)}>
                  {name}
                </button>
              ))}
            </div>
            <section className="rw-source-section">
              <div className="rw-section-head">
                <h2>研究资料</h2>
                <button
                  className="rw-text-button"
                  type="button"
                  disabled={loading}
                  onClick={() => {
                    setDraftSelection(selected);
                    setSearch('');
                    setPickerOpen(true);
                  }}
                >
                  从文献库选择 <Icon name="file" size={15} />
                </button>
              </div>
              {loading ? (
                <p className="rw-muted" role="status">
                  正在读取空间文献…
                </p>
              ) : selectedSources.length ? (
                <ul className="rw-selected-sources">
                  {selectedSources.map((s) => (
                    <li key={s.id}>
                      <Icon name="file" size={18} />
                      <span className="rw-source-title">{s.title}</span>
                      <span className="rw-ready">
                        <Icon name="check" size={15} />
                        解析完成
                      </span>
                      <button
                        className="rw-icon-button"
                        type="button"
                        aria-label={`移除文献：${s.title}`}
                        onClick={() => setSelected((old) => old.filter((id) => id !== s.id))}
                      >
                        ×
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="rw-source-empty">
                  <Icon name="file" size={24} />
                  <p>
                    {sources.length ? '选择本次研究要使用的文献' : '先为这次研究准备资料'}
                    <span>
                      {sources.length
                        ? '支持最多 20 篇已解析文献，研究范围由你确定。'
                        : '导入 PDF 并完成解析后，就可以在这里选择。'}
                    </span>
                  </p>
                  {!sources.length && onLibrary && (
                    <button className="rw-secondary" type="button" onClick={onLibrary}>
                      前往文献库
                    </button>
                  )}
                </div>
              )}
            </section>
            <details className="rw-constraints">
              <summary>
                补充约束（可选）<span>资源、语言、保留模块</span>
              </summary>
              <label htmlFor="research-resource">希望遵守哪些条件？</label>
              <textarea
                id="research-resource"
                rows={2}
                maxLength={1200}
                value={resource}
                onChange={(e) => setResource(e.target.value)}
                placeholder="例如：单卡 8GB；保留编码器；中文报告；同时交付训练和推理图。"
              />
            </details>
            <footer className="rw-composer-footer">
              <span>
                {selected.length ? `已选 ${selected.length} 篇文献` : '尚未选择文献'}
                {!canWrite && ' · 当前账号仅可查看'}
              </span>
              <button
                className="rw-primary"
                type="submit"
                disabled={!canWrite || busy || !goal.trim() || !selected.length}
              >
                {busy ? '正在保存…' : '开始研究'}
              </button>
            </footer>
          </form>
          <section className="rw-history" ref={historyRef} tabIndex={-1}>
            <div className="rw-section-head">
              <h2>最近研究</h2>
              {history.length > 5 && (
                <button
                  type="button"
                  className="rw-text-button"
                  onClick={() => setExpandedHistory((v) => !v)}
                >
                  {expandedHistory ? '收起' : '查看全部'}
                </button>
              )}
            </div>
            {loading ? (
              <p className="rw-muted">正在读取研究记录…</p>
            ) : !history.length ? (
              <p className="rw-muted">还没有研究记录。完成第一次提交后，可以在这里继续查看。</p>
            ) : (
              <ul>
                {visibleHistory.map((h) => (
                  <li key={h.id}>
                    <Icon name="file" size={19} />
                    <button type="button" className="rw-history-title" onClick={() => openRun(h.id)}>
                      {h.goal}
                      <small>{dateLabel(h.created_at)}</small>
                    </button>
                    <span className={`rw-history-status ${h.state === 'succeeded' ? 'rw-success' : ''}`}>
                      {h.state === 'succeeded' && <Icon name="check" size={16} />}
                      {labels[h.state] ?? '待处理'}
                    </span>
                    <button type="button" className="rw-text-button" onClick={() => openRun(h.id)}>
                      {h.state === 'succeeded' ? '查看成果' : '继续研究'}
                      <Icon name="arrow" size={16} />
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      ) : (
        <>
          <button className="rw-back rw-text-button" type="button" disabled={busy} onClick={() => openRun()}>
            <span aria-hidden="true">←</span> 返回研究工作台
          </button>
          {detailLoading ? (
            <div className="rw-loading" role="status">
              正在读取研究计划与成果…
            </div>
          ) : !run ? (
            <div className="rw-empty">
              <h1>暂时未能读取这项研究</h1>
              <p>可以重试，或返回研究工作台选择其他记录。</p>
              <button className="rw-secondary" onClick={() => setRefreshKey((k) => k + 1)}>
                重新读取
              </button>
            </div>
          ) : (
            <>
              <header className="rw-heading rw-detail-heading">
                <div>
                  <h1>{run.goal}</h1>
                  <p>
                    {run.sources?.length ?? new Set(evidence.map((e) => e.version_id)).size} 篇文献{' '}
                    <span>·</span> 第 {revisionNumber} 版 <span>·</span>{' '}
                    <span className={run.state === 'succeeded' ? 'rw-success' : ''}>
                      {labels[run.state] ?? '待处理'}
                    </span>
                  </p>
                </div>
                <div className="rw-header-actions">
                  <button type="button" className="rw-secondary" disabled={busy} onClick={newResearch}>
                    新建研究
                  </button>
                  {run.artifacts.length ? (
                    <details className="rw-export">
                      <summary className="rw-primary">
                        导出成果 <span aria-hidden="true">⌄</span>
                      </summary>
                      <div className="rw-export-menu">
                        {run.artifacts.map((a) => (
                          <a key={a.id} href={`/api/v1/agent/artifacts/${a.id}/export?format=md`}>
                            {kinds[a.kind] ?? '研究成果'}
                            <small>{a.body.title}</small>
                          </a>
                        ))}
                      </div>
                    </details>
                  ) : (
                    <button className="rw-primary" disabled>
                      导出成果
                    </button>
                  )}
                </div>
              </header>
              <ol className="rw-stages" aria-label="研究进度">
                {stages.map((stage, i) => {
                  const items = run.nodes.filter(stage.match);
                  const done = items.length > 0 && items.every((n) => n.status === 'succeeded');
                  const working = items.some((n) => n.status === 'running');
                  const attention = stage.title === '审阅成果' && run.state === 'waiting_review';
                  return (
                    <li
                      key={stage.title}
                      data-state={attention ? 'attention' : done ? 'done' : working ? 'current' : 'pending'}
                    >
                      <span className="rw-stage-label">
                        {stage.title}
                        {done && !attention ? (
                          <Icon name="check" size={17} />
                        ) : (
                          <span className="rw-stage-dot" />
                        )}
                      </span>
                      <small>
                        {attention
                          ? '等待修订'
                          : done
                            ? '已完成'
                            : working
                              ? '进行中'
                              : !items.length && run.nodes.length
                                ? '本次无需此步骤'
                                : i === 0 && !run.nodes.length
                                  ? '正在规划'
                                  : '待执行'}
                      </small>
                    </li>
                  );
                })}
              </ol>
              {run.error?.reason && (
                <div className="rw-notice" role="status">
                  <p>
                    {reasonText[run.error.reason] ?? '研究已暂停，已有成果已保留。请在执行记录中查看详情。'}
                  </p>
                  {run.state === 'waiting_review' && (
                    <button
                      type="button"
                      className="rw-text-button"
                      onClick={() => feedbackRef.current?.focus()}
                    >
                      填写修改要求
                    </button>
                  )}
                </div>
              )}
              <div
                className="rw-tabs"
                role="tablist"
                aria-label="研究详情"
                onKeyDown={(e) => {
                  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
                  e.preventDefault();
                  const tabs: Tab[] = ['results', 'evidence', 'execution'];
                  const index = tabs.indexOf(tab);
                  const next =
                    e.key === 'Home'
                      ? 0
                      : e.key === 'End'
                        ? 2
                        : (index + (e.key === 'ArrowRight' ? 1 : 2)) % 3;
                  setTab(tabs[next]);
                  document.getElementById('rw-tab-' + tabs[next])?.focus();
                }}
              >
                {(
                  [
                    ['results', '研究成果'],
                    ['evidence', '证据与来源'],
                    ['execution', '执行记录'],
                  ] as const
                ).map(([key, title]) => (
                  <button
                    key={key}
                    id={'rw-tab-' + key}
                    role="tab"
                    type="button"
                    aria-selected={tab === key}
                    aria-controls={'rw-panel-' + key}
                    tabIndex={tab === key ? 0 : -1}
                    onClick={() => setTab(key)}
                  >
                    {title}
                    {key === 'evidence' && evidence.length > 0 && <span>{evidence.length}</span>}
                  </button>
                ))}
              </div>
              <div
                className="rw-tab-panel"
                role="tabpanel"
                id={'rw-panel-' + tab}
                aria-labelledby={'rw-tab-' + tab}
              >
                {tab === 'results' && (
                  <>
                    {primaryArtifacts.length ? (
                      primaryArtifacts.map(artifactView)
                    ) : (
                      <div className="rw-empty">
                        <Icon name="book" size={30} />
                        <h2>
                          {activeStates.has(run.state)
                            ? '研究正在进行，成果会陆续出现'
                            : '这项研究尚未形成可交付成果'}
                        </h2>
                        <p>
                          {activeStates.has(run.state)
                            ? '可以在执行记录中查看当前步骤；阅读完成的论文档案也会保存在下方。'
                            : '已有资料与执行记录已保留。请查看提示后补充说明或调整目标。'}
                        </p>
                        <button className="rw-text-button" type="button" onClick={() => setTab('execution')}>
                          查看执行记录
                        </button>
                      </div>
                    )}
                    {['paper_profile', 'review'].map((kind) => {
                      const items = run.artifacts.filter((a) => a.kind === kind);
                      return (
                        items.length > 0 && (
                          <details
                            className="rw-supporting"
                            key={kind}
                            open={kind === 'review' && run.state === 'waiting_review'}
                          >
                            <summary>
                              {kind === 'review' ? '审阅意见' : '论文档案'} <span>{items.length} 份</span>
                            </summary>
                            {items.map(artifactView)}
                          </details>
                        )
                      );
                    })}
                  </>
                )}
                {tab === 'evidence' && (
                  <section>
                    <div className="rw-section-head">
                      <h2>证据与来源</h2>
                      <span className="rw-muted">{evidence.length} 条原文片段</span>
                    </div>
                    <p className="rw-muted">点击引用编号定位原文片段；打开原文可继续核对上下文。</p>
                    {!evidence.length ? (
                      <p className="rw-empty">当前尚未保存可引用的原文证据。</p>
                    ) : (
                      evidence.map((e, i) => (
                        <article
                          id={'rw-evidence-' + e.id}
                          key={e.id}
                          tabIndex={-1}
                          className={`rw-evidence-item ${evidenceFocus === e.id ? 'rw-evidence-focused' : ''}`}
                        >
                          <div className="rw-section-head">
                            <h3>
                              <span className="rw-evidence-number">[{i + 1}]</span>{' '}
                              {run.sources?.find((s) => s.version_id === e.version_id)?.title ??
                                sources.find((s) => s.id === e.version_id)?.title ??
                                '来源文献'}
                            </h3>
                            <span className="rw-muted">第 {e.page} 页</span>
                          </div>
                          <blockquote>{e.text}</blockquote>
                          <button
                            type="button"
                            className="rw-text-button"
                            onClick={() => onRead(e.version_id)}
                          >
                            打开原文 <Icon name="source" size={15} />
                          </button>
                        </article>
                      ))
                    )}
                  </section>
                )}
                {tab === 'execution' && (
                  <section>
                    <div className="rw-section-head">
                      <h2>执行计划</h2>
                      <span className="rw-muted">
                        {run.nodes.filter((n) => n.status === 'succeeded').length}/{run.nodes.length}{' '}
                        个子任务完成
                      </span>
                    </div>
                    {!run.nodes.length ? (
                      <p className="rw-muted">正在根据研究目标组织计划。</p>
                    ) : (
                      <ol className="rw-plan">
                        {run.nodes.map((n) => (
                          <li key={n.id}>
                            <span className="rw-plan-icon">
                              <Icon name={n.status === 'succeeded' ? 'check' : 'clock'} size={18} />
                            </span>
                            <div>
                              <strong>{kinds[capabilityKinds[n.capability]] ?? '研究子任务'}</strong>
                              <small>{labels[n.role] ?? '研究助手'}</small>
                            </div>
                            <span>{labels[n.status] ?? '待处理'}</span>
                          </li>
                        ))}
                      </ol>
                    )}
                    <TaskEvents key={run.id + run.state} run={run.id} />
                    <details className="rw-diagnostics">
                      <summary>调用记录与用量</summary>
                      <p>
                        模型 {run.model_used}/{run.policy.model_limit} 次 · 工具 {run.tool_used}/
                        {run.policy.tool_limit} 次
                      </p>
                      <ul>
                        {run.calls.map((c) => (
                          <li key={c.id}>
                            <span>
                              {c.kind === 'model' ? '模型调用' : '工具调用'} · {c.name} · {c.status}
                            </span>
                            <small>{JSON.stringify(c.usage)}</small>
                          </li>
                        ))}
                      </ul>
                      {run.error?.reason && <p>诊断标识：{run.error.reason}</p>}
                    </details>
                    {activeStates.has(run.state) && (
                      <button
                        className="rw-secondary"
                        type="button"
                        disabled={busy || !canWrite}
                        onClick={() =>
                          void action(async () => {
                            await api(`/runs/${run.id}/cancel`, { method: 'POST' });
                            setRefreshKey((k) => k + 1);
                          })
                        }
                      >
                        取消研究
                      </button>
                    )}
                  </section>
                )}
              </div>
              <section className="rw-feedback">
                <h2>继续完善这项研究</h2>
                <p className="rw-muted">说明保留什么、修改什么；有效证据可复用，成果会保存为新版本。</p>
                <label className="rw-sr-only" htmlFor="research-feedback">
                  修改要求或补充说明
                </label>
                <div className="rw-feedback-input">
                  <textarea
                    ref={feedbackRef}
                    id="research-feedback"
                    rows={2}
                    maxLength={3000}
                    value={feedback}
                    onChange={(e) => setFeedback(e.target.value)}
                    disabled={!canWrite || !canRevise || busy}
                    placeholder={
                      activeStates.has(run.state)
                        ? '研究正在执行，结束后可以提交修改要求。'
                        : '例如：保留编码器，将显存约束改为 8GB，更新方案和实验计划。'
                    }
                  />
                  <button
                    className="rw-primary"
                    type="button"
                    disabled={busy || !canWrite || !feedback.trim() || !canRevise}
                    onClick={() => void revise()}
                  >
                    {busy ? '正在保存…' : '生成新版本'}
                  </button>
                </div>
                {run.state === 'waiting_input' && (
                  <button
                    className="rw-text-button"
                    type="button"
                    disabled={busy || !canWrite || !feedback.trim()}
                    onClick={() => void clarify()}
                  >
                    补充说明并恢复当前任务
                  </button>
                )}
                <div className="rw-version-meta">
                  <Icon name="file" size={14} />
                  当前版本：第 {revisionNumber} 版{' '}
                  {dateLabel(run.created_at) && ` · ${dateLabel(run.created_at)}`}
                  {run.predecessor_id && (
                    <button
                      type="button"
                      className="rw-text-button"
                      onClick={() => openRun(run.predecessor_id)}
                    >
                      查看上一版
                    </button>
                  )}
                </div>
              </section>
            </>
          )}
        </>
      )}
      <details className="rw-preferences">
        <summary>研究偏好与确认记忆</summary>
        <p className="rw-muted">仅保存你明确确认的偏好，当前研究要求优先；可以随时撤回。</p>
        <label htmlFor="research-memory">新增研究偏好</label>
        <textarea
          id="research-memory"
          value={note}
          maxLength={2000}
          rows={2}
          onChange={(e) => setNote(e.target.value)}
        />
        <label className="rw-confirm">
          <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          我确认将以上内容用于后续研究
        </label>
        <button
          className="rw-secondary"
          type="button"
          disabled={!canWrite || busy || !confirmed || !note.trim()}
          onClick={() =>
            void action(async () => {
              await mutate('/agent/memories', {
                project_id: project,
                subject: note.slice(0, 80),
                text: note,
                confirmed: true,
              });
              setNote('');
              setConfirmed(false);
              await load();
            })
          }
        >
          确认保存
        </button>
        <ul>
          {memories.map((m) => (
            <li key={m.id}>
              <div>
                {m.body.text}
                <small>
                  第 {m.revision} 版 · {m.active ? (m.source_valid ? '有效' : '来源待复核') : '已撤回'}
                </small>
              </div>
              {m.active && canWrite && (
                <button
                  className="rw-text-button"
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    void action(async () => {
                      await api(`/agent/memories/${m.id}`, { method: 'DELETE' });
                      await load();
                    })
                  }
                >
                  撤回
                </button>
              )}
            </li>
          ))}
        </ul>
      </details>
      <dialog
        ref={dialog}
        className="rw-picker"
        aria-labelledby="rw-picker-title"
        onCancel={(e) => {
          e.preventDefault();
          setPickerOpen(false);
        }}
        onClose={() => setPickerOpen(false)}
      >
        <div className="rw-picker-header">
          <div>
            <h2 id="rw-picker-title">选择研究资料</h2>
            <p>最多选择 {SOURCE_LIMIT} 篇已完成解析的文献。</p>
          </div>
          <button
            type="button"
            className="rw-icon-button"
            aria-label="关闭文献选择"
            onClick={() => setPickerOpen(false)}
          >
            ×
          </button>
        </div>
        <label className="rw-search">
          <Icon name="search" size={18} />
          <input
            autoFocus
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            aria-label="搜索文献标题"
            placeholder="搜索文献标题"
          />
        </label>
        <div className="rw-picker-list">
          {sources
            .filter((s) => s.title.toLowerCase().includes(search.trim().toLowerCase()))
            .map((s) => (
              <label className="rw-picker-row" key={s.id}>
                <input
                  type="checkbox"
                  checked={draftSelection.includes(s.id)}
                  disabled={
                    !ready(s) || (!draftSelection.includes(s.id) && draftSelection.length >= SOURCE_LIMIT)
                  }
                  onChange={(e) =>
                    setDraftSelection((old) =>
                      e.target.checked ? [...old, s.id] : old.filter((id) => id !== s.id),
                    )
                  }
                />
                <Icon name="file" size={18} />
                <span>
                  {s.title}
                  <small>
                    {!ready(s)
                      ? '解析尚未就绪'
                      : s.can_query_local
                        ? '解析完成 · 混合检索可用'
                        : '解析完成 · 可读取原文章节'}
                  </small>
                </span>
              </label>
            ))}
          {!sources.filter((s) => s.title.toLowerCase().includes(search.trim().toLowerCase())).length && (
            <p className="rw-empty">
              {sources.length
                ? '没有找到匹配的文献，请换一个标题关键词。'
                : '文献库还没有资料，请先导入 PDF。'}
            </p>
          )}
        </div>
        <div className="rw-picker-footer">
          <span>
            已选 {draftSelection.length}/{SOURCE_LIMIT} 篇
          </span>
          <div>
            <button type="button" className="rw-secondary" onClick={() => setPickerOpen(false)}>
              取消
            </button>
            <button
              type="button"
              className="rw-primary"
              onClick={() => {
                setSelected(draftSelection);
                setPickerOpen(false);
              }}
            >
              确认选择
            </button>
          </div>
        </div>
      </dialog>
    </div>
  );
}

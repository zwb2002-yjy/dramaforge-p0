import { Button, Disclosure } from "../../components/ui";
import { agentMemoryStatusLabel } from "./agentPanelLabels";
import type { components } from "../../shared/api/generated";

type MemoryItem = components["schemas"]["DirectorMemoryItemRead"];
type MemoryScope = NonNullable<components["schemas"]["AgentRequest"]["memory_scope"]>;
type Selection = {
  projectId: string;
  context?: components["schemas"]["AgentUIContext"] | null;
};

const scopes: MemoryScope[] = ["shot", "scene", "episode", "project"];
const labels: Record<MemoryScope, string> = {
  project: "全片",
  episode: "本集",
  scene: "本场",
  shot: "仅此镜",
};
const otherLabels: Record<MemoryScope, string> = {
  project: "其他项目",
  episode: "其他集",
  scene: "其他场",
  shot: "其他镜头",
};

const staleReasons: Record<string, string> = {
  entity_or_profile_version: "相关对象或创作档案的版本已变化",
  scope_unconfirmed: "适用范围尚未确认",
  exception_parent_changed: "例外所依据的原规则已变化",
};

export function DirectorMemoryOutcome({
  turn,
  messages,
}: {
  turn: components["schemas"]["AgentTurnResult"];
  messages: components["schemas"]["DirectorAgentMessageRead"][];
}) {
  const label = agentMemoryStatusLabel(turn.memory_status, turn.memory_issue);
  if (!label) return null;
  const failed = turn.memory_status === "invalid";
  const request =
    failed &&
    messages.find(
      (message) =>
        message.turn_id === turn.turn_id && message.role === "user" && !message.interjection_status,
    );
  return (
    <div role={failed ? "alert" : "status"} className="studio-memory-notes">
      <p>{label}</p>
      {request && (
        <p>
          本轮原话「
          {request.content.length > 120 ? request.content.slice(0, 120) + "…" : request.content}」
        </p>
      )}
    </div>
  );
}

function scopeId(scope: MemoryScope, { projectId, context }: Selection) {
  if (scope === "project") return projectId;
  if (scope === "episode") return context?.episode_id;
  const refs = context?.selected_refs?.filter((ref) => ref.kind === scope);
  return refs?.length === 1 ? refs[0].id : null;
}

export function DirectorMemoryScope({
  selected,
  onChange,
  disabled,
  ...selection
}: Selection & {
  selected: MemoryScope | null;
  onChange: (scope: MemoryScope | null) => void;
  disabled: boolean;
}) {
  return (
    <div className="studio-memory-scope" role="group" aria-label="本条记忆范围">
      <span>记为创作参考</span>
      {scopes.map(
        (scope) =>
          scopeId(scope, selection) && (
            <Button
              key={scope}
              tone={scope === selected ? "primary" : "ghost"}
              disabled={disabled}
              aria-pressed={scope === selected}
              onClick={() => onChange(scope === selected ? null : scope)}
            >
              {labels[scope]}
            </Button>
          ),
      )}
      {selected && <small>仅本条发送时请求记住，不修改作品。再点一次取消。</small>}
    </div>
  );
}

export function DirectorMemoryNotes({
  items,
  threadId,
  skillId,
  replacing,
  saving,
  onSave,
  onPrepare,
  canPrepare,
  promotingId,
  onPromote,
  onWithdraw,
  ...selection
}: Selection & {
  items: MemoryItem[];
  threadId: string;
  skillId?: string | null;
  replacing: boolean;
  saving: boolean;
  onSave: (id: string) => void;
  onPrepare: (prompt: string) => void;
  canPrepare: boolean;
  promotingId?: string | null;
  onPromote?: (id: string) => void;
  onWithdraw?: (id: string) => void;
}) {
  const current = (item: MemoryItem) =>
    Boolean(
      item.scope_type &&
      item.scope_entity_id &&
      scopeId(item.scope_type, selection) === item.scope_entity_id,
    );
  const elsewhere = items.filter(
    (item) => item.scope_type && item.scope_entity_id && !current(item),
  );
  const here = items.filter((item) => !elsewhere.includes(item));

  function note(item: MemoryItem) {
    const scope = item.scope_type;
    const label =
      scope && item.scope_entity_id
        ? current(item)
          ? labels[scope]
          : otherLabels[scope]
        : "范围待确认";
    const quote = item.quotes.join(" / ");
    const local = item.source_thread_id === threadId;
    const editable = current(item) && local && item.status === "active" && Boolean(quote);
    const parent = item.exception_to && here.find((entry) => entry.id === item.exception_to);
    return (
      <li key={item.id}>
        <strong>
          {label} · <span>{item.status === "stale" ? "已过期，仅供回顾。" : "有效"}</span>
        </strong>
        <p>{quote}</p>
        {item.promoted && <p>已提升为全片规则。</p>}
        {item.status === "stale" && item.stale_reason && (
          <p>失效原因 · {staleReasons[item.stale_reason] ?? "请核对原始记录"}</p>
        )}
        {item.exception_to && (
          <p>局部例外 · {parent ? parent.quotes.join(" / ") : "原规则请按出处核对"}</p>
        )}
        <Disclosure title="记忆出处" compact lazy>
          <p>对话：{local ? "本对话" : (item.source_thread_id ?? "待确认")}</p>
          <p>适用对象：{item.scope_entity_id ?? "待确认"}</p>
          <p>原消息：{item.evidence_message_ids.join("、") || "待确认"}</p>
          {item.exception_to && <p>例外对应的记忆：{item.exception_to}</p>}
        </Disclosure>
        <div className="df-section-actions">
          {item.promotion_eligible && onPromote && (
            <Button
              size="small"
              disabled={promotingId === item.id}
              onClick={() => onPromote(item.id)}
            >
              提升到全片
            </Button>
          )}
          {item.promoted && onWithdraw && (
            <Button
              size="small"
              disabled={promotingId === item.id}
              onClick={() => onWithdraw(item.id)}
            >
              撤回全片规则
            </Button>
          )}
          {editable && (
            <>
              <Button
                size="small"
                disabled={!canPrepare}
                onClick={() => onPrepare(`请纠正${label}的创作参考「${quote}」，改为：`)}
              >
                起草纠正
              </Button>
              <Button
                size="small"
                disabled={!canPrepare}
                onClick={() => onPrepare(`请忘记${label}的创作参考「${quote}」。`)}
              >
                起草遗忘请求
              </Button>
            </>
          )}
          {item.personal_skill_eligible &&
            item.status === "active" &&
            skillId !== item.id &&
            (!item.source_thread_id || local) &&
            (!scope || (scope === "project" && current(item))) && (
              <Button size="small" disabled={saving} onClick={() => onSave(item.id)}>
                {replacing ? "替换项目个人创作技能" : "保存为项目个人创作技能"}
              </Button>
            )}
        </div>
      </li>
    );
  }
  return (
    <section className="studio-memory-notes" aria-label="创作参考">
      <p>记忆供后续讨论参考。纠正和遗忘请求需在空白输入框核对后发送。</p>
      {here.length > 0 && <ul>{here.map(note)}</ul>}
      {elsewhere.length > 0 && (
        <Disclosure title={`其他对象的记忆（${elsewhere.length}）`} compact lazy>
          <ul>{elsewhere.map(note)}</ul>
        </Disclosure>
      )}
    </section>
  );
}

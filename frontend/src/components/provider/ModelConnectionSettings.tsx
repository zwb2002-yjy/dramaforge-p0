import { useState } from "react";
import { Button, Field, Select, Alert } from "../ui";
import { useSettingsWorkspace } from "../../hooks/useSettingsWorkspace";
import type { WorkspaceRead } from "../../features/access/api";
import { ProviderList } from "./ProviderList";

function WorkspaceSelector({
  workspaces,
  selectedWorkspaceId,
  onChange,
}: {
  workspaces: WorkspaceRead[];
  selectedWorkspaceId: string | null;
  onChange: (workspaceId: string | null) => void;
}) {
  return (
    <Field>
      工作空间
      <Select
        aria-label="设置工作空间"
        value={selectedWorkspaceId ?? ""}
        onChange={(event) => onChange(event || null)}
      >
        {workspaces.map((workspace) => (
          <option key={workspace.id} value={workspace.id}>
            {workspace.name}
          </option>
        ))}
      </Select>
    </Field>
  );
}

export function ModelConnectionSettings({ fixedWorkspaceId }: { fixedWorkspaceId?: string } = {}) {
  const { workspaces, selectedWorkspaceId, selectWorkspace } = useSettingsWorkspace(
    undefined,
    !fixedWorkspaceId,
  );
  const [adding, setAdding] = useState(false);
  const workspaceId = fixedWorkspaceId ?? selectedWorkspaceId;

  return (
    <section className="df-model-settings" data-testid="model-settings-panel">
      {workspaces.isError ? (
        <Alert
          role="alert"
          type="error"
          showIcon
          description={
            <>
              无法读取工作空间。<Button onClick={() => void workspaces.refetch()}>重试</Button>
            </>
          }
        />
      ) : workspaces.isPending ? (
        !workspaceId && <p role="status">正在读取工作空间…</p>
      ) : !fixedWorkspaceId && (workspaces.data ?? []).length > 1 ? (
        <div className="df-settings-section">
          <WorkspaceSelector
            workspaces={workspaces.data ?? []}
            selectedWorkspaceId={selectedWorkspaceId}
            onChange={selectWorkspace}
          />
        </div>
      ) : null}
      {workspaceId ? (
        <>
          <p className="muted">在这里接入服务和模型。在项目设置中选择图片、视频和语音默认。</p>
          <ProviderList
            key={`providers-${workspaceId}`}
            workspaceId={workspaceId}
            adding={adding}
            onAddingChange={setAdding}
          />
        </>
      ) : (
        !workspaces.isPending && <p className="muted">请先创建工作空间。</p>
      )}
    </section>
  );
}

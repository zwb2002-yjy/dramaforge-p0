import { Button } from "../../components/ui";
import type { SettingsSection } from "../../lib/workspaceRoutes";
import type { ProjectRead } from "../project/api";
import {
  AccountSettingsPage,
  ModelConnectionSettingsPage,
  OperationsSettingsPage,
  ProjectSettingsPage,
  WorkspaceSettingsPage,
} from "./SettingsPanels";

const sections: ReadonlyArray<{ key: SettingsSection; label: string }> = [
  { key: "account", label: "账号" },
  { key: "workspace", label: "工作空间" },
  { key: "models", label: "模型" },
  { key: "operations", label: "系统运维" },
];

export default function SettingsDrawerContent({
  section,
  project,
  projectSettings,
  focus,
  onSelect,
  onLogout,
}: {
  section: SettingsSection;
  project?: ProjectRead;
  projectSettings: boolean;
  focus?: "voice";
  onSelect: (section: SettingsSection, projectSettings?: boolean) => void;
  onLogout: () => void;
}) {
  return (
    <div className="studio-settings-content">
      <nav className="studio-settings-sections" aria-label="设置分类">
        {sections.map(({ key, label }) => (
          <Button
            key={key}
            tone={key === section ? "accent" : "ghost"}
            type="button"
            aria-current={key === section ? "page" : undefined}
            onClick={() => onSelect(key)}
          >
            {label}
          </Button>
        ))}
      </nav>
      {section === "account" && <AccountSettingsPage onLogout={onLogout} />}
      {section === "workspace" && <WorkspaceSettingsPage preserveProjectScope={Boolean(project)} />}
      {section === "models" && (
        <>
          {project && (
            <nav className="studio-settings-sections" aria-label="模型范围">
              <Button
                tone={!projectSettings ? "accent" : "ghost"}
                aria-pressed={!projectSettings}
                onClick={() => onSelect("models")}
              >
                工作空间连接
              </Button>
              <Button
                tone={projectSettings ? "accent" : "ghost"}
                aria-pressed={projectSettings}
                onClick={() => onSelect("models", true)}
              >
                当前项目模型
              </Button>
            </nav>
          )}
          {project && projectSettings ? (
            <ProjectSettingsPage projectId={project.id} focus={focus} />
          ) : (
            <ModelConnectionSettingsPage workspaceId={project?.workspace_id} />
          )}
        </>
      )}
      {section === "operations" && <OperationsSettingsPage />}
    </div>
  );
}

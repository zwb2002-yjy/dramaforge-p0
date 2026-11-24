import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  Button,
  Field,
  Fieldset,
  Input,
  Select,
  Card,
  Alert,
  Form,
  Row,
  Col,
  Flex,
  ActionLink,
} from "../../components/ui";
import { createProject } from "./api";
import { type WorkspaceRead } from "../access/api";
import { queryKeys } from "../../lib/queryKeys";
import "./create-project-form.css";
import { fetchProjectCreativeOptions } from "./creative-options";
import { ProjectIntentFields } from "./ProjectIntentFields";
import {
  EMPTY_PROJECT_INTENT,
  projectIntentInput,
  type ProjectIntentValues,
} from "./projectIntent";

type ProjectValues = ProjectIntentValues & {
  aspectRatio: "9:16" | "16:9";
  genre: string;
  style: string;
};
const INITIAL_VALUES: ProjectValues = {
  ...EMPTY_PROJECT_INTENT,
  aspectRatio: "9:16",
  genre: "",
  style: "",
};

type Props = {
  open: boolean;
  workspaceId: string | null;
  workspaces: WorkspaceRead[];
  onWorkspaceChange: (id: string | null) => void;
  onCancel: () => void;
  onCreated: (id: string) => void;
};

export function CreateProjectForm({
  open,
  workspaceId,
  workspaces,
  onWorkspaceChange,
  onCancel,
  onCreated,
}: Props) {
  const queryClient = useQueryClient();
  const nameInput = useRef<HTMLInputElement>(null);
  const [form] = Form.useForm<ProjectValues>();
  const name = Form.useWatch("name", form) ?? INITIAL_VALUES.name;
  const options = useQuery({
    queryKey: queryKeys.project.creativeOptions(workspaceId),
    queryFn: fetchProjectCreativeOptions,
    enabled: open && Boolean(workspaceId),
    staleTime: 60_000,
  });
  const create = useMutation({
    mutationFn: (values: ProjectValues) => {
      const { name, aspectRatio, genre, style } = values;
      if (!workspaceId || !workspaces.some((workspace) => workspace.id === workspaceId))
        throw new Error("请先选择工作空间");
      if (!name.trim()) throw new Error("请输入项目名称");
      if (!values.workType) throw new Error("请选择作品类型");
      return createProject({
        ...projectIntentInput(values),
        work_type: values.workType,
        workspace_id: workspaceId,
        name: name.trim(),
        aspect_ratio: aspectRatio,
        ...(genre ? { genre_key: genre } : {}),
        ...(style ? { style_key: style } : {}),
      });
    },
    onSuccess: async (project) => {
      await queryClient.invalidateQueries({ queryKey: queryKeys.workspace.projectsRoot() });
      onCreated(project.id);
    },
  });
  const hasWorkspace = workspaces.some((workspace) => workspace.id === workspaceId);
  useEffect(() => {
    if (open && hasWorkspace) nameInput.current?.focus();
  }, [open, hasWorkspace]);
  return (
    <Card className="df-create-panel" aria-label="新建项目" hidden={!open}>
      <header className="panel-header">
        <h2>项目信息</h2>
      </header>
      <Form
        name="project-create"
        form={form}
        layout="vertical"
        initialValues={INITIAL_VALUES}
        className="df-project-create-form"
        onFinish={(values) => {
          if (!create.isPending) create.mutate(values);
        }}
      >
        <Fieldset disabled={create.isPending || !hasWorkspace}>
          <Form.Item
            label="项目名"
            name="name"
            rules={[{ required: true, whitespace: true, message: "请输入项目名称" }]}
          >
            <Input ref={nameInput} aria-label="项目名" required />
          </Form.Item>
          {workspaces.length > 1 && (
            <Field>
              保存到工作空间
              <Select
                aria-label="新项目工作空间"
                value={workspaceId ?? ""}
                onChange={(event) => onWorkspaceChange(event || null)}
              >
                {workspaces.map((workspace) => (
                  <option key={workspace.id} value={workspace.id}>
                    {workspace.name}
                  </option>
                ))}
              </Select>
            </Field>
          )}
          <ProjectIntentFields
            additionalOptions={
              <>
                <Row gutter={["var(--df-space-4)", "var(--df-space-4)"]}>
                  <Col xs={24} sm={8}>
                    <Form.Item label="画幅" name="aspectRatio">
                      <Select aria-label="画幅">
                        <option value="9:16">9:16 竖屏</option>
                        <option value="16:9">16:9 横屏</option>
                      </Select>
                    </Form.Item>
                  </Col>
                  <Col xs={24} sm={8}>
                    <Form.Item label="题材偏好" name="genre">
                      <Select aria-label="题材偏好" disabled={options.isPending || options.isError}>
                        <option value="">暂不指定</option>
                        {(options.data?.genres ?? []).map((item) => (
                          <option key={item.key} value={item.key}>
                            {item.display_name}
                          </option>
                        ))}
                      </Select>
                    </Form.Item>
                  </Col>
                  <Col xs={24} sm={8}>
                    <Form.Item label="画面风格" name="style">
                      <Select aria-label="画面风格" disabled={options.isPending || options.isError}>
                        <option value="">暂不指定</option>
                        {(options.data?.styles ?? []).map((item) => (
                          <option key={item.key} value={item.key}>
                            {item.display_name}
                          </option>
                        ))}
                      </Select>
                    </Form.Item>
                  </Col>
                </Row>
                {options.isError && (
                  <p role="alert">
                    无法读取类型与风格。
                    <Button type="button" onClick={() => void options.refetch()}>
                      重试
                    </Button>
                  </p>
                )}
              </>
            }
          />
        </Fieldset>
        {!hasWorkspace && (
          <p role="status">
            请先
            <ActionLink to="/" search={{ panel: "workspace" }} tone="ghost">
              创建工作空间
            </ActionLink>
            ，再新建项目。
          </p>
        )}
        {create.isError && (
          <Alert role="alert" type="error" showIcon description={<>{create.error.message}</>} />
        )}
        <Flex component="footer" justify="flex-end" wrap gap="var(--df-space-3)">
          <Button onClick={onCancel} disabled={create.isPending}>
            取消
          </Button>
          <Button
            tone="primary"
            type="submit"
            disabled={!hasWorkspace || !name.trim() || create.isPending}
          >
            {create.isPending ? "正在创建…" : "创建并进入工作台"}
          </Button>
        </Flex>
      </Form>
    </Card>
  );
}

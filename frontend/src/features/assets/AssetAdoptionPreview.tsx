import { FilmVersionImpact } from "../../components/FilmVersionImpact";
import { Alert, Button, Field, Input, Textarea } from "../../components/ui";
import { assetKindLabel } from "../../lib/assetLabels";
import {
  draftFromPublicDisplay,
  publicDisplayTagsAreValid,
  type PublicDisplayDraft,
} from "./adoptionDisplay";
import { roleLabel, type AssetAdoptionEligibility, type AssetPublicDisplay } from "./api";

export function AssetAdoptionPreview({
  eligibility,
  loading,
  error,
  retry,
  draft,
  onChange,
  locked,
  originalDisplay,
}: {
  eligibility: AssetAdoptionEligibility | undefined;
  loading: boolean;
  error: string | null;
  retry: () => void;
  draft: PublicDisplayDraft;
  onChange: (draft: PublicDisplayDraft) => void;
  locked: boolean;
  originalDisplay?: AssetPublicDisplay;
}) {
  const pendingDisplay = originalDisplay && draftFromPublicDisplay(originalDisplay);
  const display = pendingDisplay ?? draft;
  const registration = Boolean(pendingDisplay) || (eligibility && eligibility.status !== "private");
  return (
    <section aria-label="采用范围预览" data-testid="asset-adoption-preview">
      {loading && <p role="status">正在核对素材的登记范围…</p>}
      {error && (
        <Alert
          type="error"
          showIcon
          description={error}
          action={<Button onClick={retry}>重新读取</Button>}
        />
      )}
      {eligibility?.status === "private" && !pendingDisplay && <p>此版本只保存在当前项目。</p>}
      {eligibility?.character_version_impact && (
        <FilmVersionImpact impacts={[eligibility.character_version_impact]} adoption />
      )}
      {eligibility?.scene_version_impact && (
        <FilmVersionImpact impacts={[eligibility.scene_version_impact]} kind="scene" adoption />
      )}
      {registration && (
        <>
          <p>库中登记可由你在同一账号的各个工作区查看。</p>
          {eligibility?.status === "restricted" && (
            <Alert type="warning" showIcon description="本次可登记展示信息。受限素材暂不可取用。" />
          )}
          {eligibility && eligibility.generated_members.length > 0 && (
            <ul aria-label="本次登记的生成素材">
              {eligibility.generated_members.map((member, index) => (
                <li key={index}>
                  {assetKindLabel(member.media_kind)}
                  {member.reference_role && ` · ${roleLabel(member.reference_role)}`}
                  {member.available ? " · 可用" : " · 受限"}
                </li>
              ))}
            </ul>
          )}
          <Field>
            库中显示名称
            <Input
              aria-label="库中显示名称"
              value={display.name}
              maxLength={160}
              disabled={locked}
              onChange={(event) => onChange({ ...draft, name: event.target.value })}
            />
          </Field>
          <Field>
            库中简短说明
            <Textarea
              aria-label="库中简短说明"
              value={display.description}
              maxLength={2000}
              rows={2}
              disabled={locked}
              onChange={(event) => onChange({ ...draft, description: event.target.value })}
            />
          </Field>
          <Field>
            库中标签
            <Input
              aria-label="库中标签"
              value={display.tags}
              disabled={locked}
              placeholder="用逗号分隔"
              onChange={(event) => onChange({ ...draft, tags: event.target.value })}
            />
          </Field>
          {!publicDisplayTagsAreValid(display.tags) && (
            <p role="alert">最多 20 个标签，每个不超过 80 字。</p>
          )}
        </>
      )}
    </section>
  );
}

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useContext, useEffect, useRef, useState } from "react";

import {
  Alert,
  Badge,
  Button,
  EmptyState,
  Field,
  Input,
  PageHeader,
  SectionHeader,
  Select,
} from "../../components/ui";
import { apiGet, apiSend, fetchCsrf, publicItemContentUrl, publicItemHash } from "../../lib/api";
import { StudioSelection } from "../../components/workstation/StudioSelection";
import { focusProjectDirector } from "../../components/workstation/projectNavigation";
import { assetKindLabel } from "../../lib/assetLabels";
import { queryKeys } from "../../lib/queryKeys";
import type { components } from "../../shared/api/generated";
import { PublicVariantForm } from "./PublicVariantForm";
import { loadPublicLinks } from "./publicLinks";
import "./asset-gallery.css";

type Publication = components["schemas"]["PublicAssetReadModel"];
type Link = components["schemas"]["PublicLinkReadModel"];
type AssetPage = components["schemas"]["PublicAssetPage"];
const pageSize = 24;
const statusLabels: Record<string, string> = {
  available: "可引用",
  restricted: "使用受限",
  withdrawn: "已撤回",
};

function MediaPreview({
  publication,
  item,
  projectId,
  link,
}: {
  publication: Publication;
  item: Publication["items"][number];
  projectId: string;
  link?: Link;
}) {
  const showAttachment = useContext(StudioSelection)?.showAttachment;
  const player = useRef<HTMLVideoElement>(null);
  const [failed, setFailed] = useState(false);
  const [ready, setReady] = useState(false);
  const url = publicItemContentUrl(publication.id, item.id);
  const image = item.media_kind === "image";
  const video = item.media_kind === "video";
  const visual = image
    ? ["image/jpeg", "image/png", "image/webp"].includes(item.mime_type ?? "")
    : video && item.mime_type === "video/mp4";
  const linked = Boolean(link && !link.detached_at && link.availability === "available");
  const hash = useQuery({
    queryKey: queryKeys.asset.publicItemHash(
      projectId,
      link?.id ?? "",
      item.id,
      link?.version ?? 0,
    ),
    queryFn: ({ signal }) => publicItemHash(projectId, link!.id, item.id, signal),
    enabled: linked && visual,
    retry: false,
  });
  function attach() {
    if (!link || !showAttachment || !hash.data || !ready || !linked) return;
    const time = video ? Math.floor((player.current?.currentTime ?? 0) * 1000) : null;
    showAttachment({
      label: publication.safe_name,
      part: {
        kind: "public_asset",
        public_asset_link_id: link.id,
        publication_item_id: item.id,
        expected_content_hash: hash.data,
        transform: { max_edge: 1024, frame_time_ms: time },
      },
    });
    focusProjectDirector();
  }
  if (failed) return <p role="status">此项素材当前无法预览</p>;
  const onError = () => setFailed(true);
  return (
    <div className="df-public-asset-media">
      {image ? (
        <img
          className="qc-public-preview"
          src={url}
          alt={publication.safe_name}
          onLoad={() => setReady(true)}
          onError={onError}
        />
      ) : video ? (
        <video
          ref={player}
          className="qc-public-preview"
          src={url}
          controls
          preload="metadata"
          aria-label={publication.safe_name}
          onLoadedData={() => setReady(true)}
          onError={onError}
        />
      ) : item.media_kind === "audio" ? (
        <audio
          className="qc-public-preview"
          src={url}
          controls
          preload="metadata"
          aria-label={publication.safe_name}
          onError={onError}
        />
      ) : (
        <p>此格式没有内嵌预览</p>
      )}
      {linked && visual && (
        <Button tone="ghost" disabled={!ready || !hash.data || hash.isError} onClick={attach}>
          {video ? "将当前帧附给导演" : "将图片附给导演"}
        </Button>
      )}
      {linked && hash.isError && <p role="status">无法确认项目引用的素材版本</p>}
    </div>
  );
}

export function PublicAssetLibrary({ projectId }: { projectId: string }) {
  const client = useQueryClient();
  const showAttachment = useContext(StudioSelection)?.showAttachment;
  useEffect(() => () => showAttachment?.(null), [showAttachment]);
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");
  const [offset, setOffset] = useState(0);
  const [variant, setVariant] = useState<{ asset: Publication; link: Link } | null>(null);
  const [opened, setOpened] = useState<string | null>(null);
  const queryKey = queryKeys.asset.publicLibrary(projectId, q, status, offset);
  const linksKey = queryKeys.asset.publicLinks(projectId);
  const library = useQuery({
    queryKey,
    queryFn: ({ signal }) => {
      const params = new URLSearchParams({ q, limit: String(pageSize), offset: String(offset) });
      if (status) params.set("status", status);
      return apiGet<AssetPage>(`/api/v1/public-assets?${params}`, undefined, signal);
    },
  });
  const links = useQuery({
    queryKey: linksKey,
    queryFn: ({ signal }) => loadPublicLinks(projectId, signal),
  });
  const change = useMutation({
    mutationFn: async ({ asset, link }: { asset: Publication; link: Link | undefined }) => {
      const base = `/api/v1/projects/${projectId}/public-asset-links`;
      const csrf = await fetchCsrf();
      return link
        ? apiSend<Link>(
            "PATCH",
            `${base}/${link.id}`,
            { expected_version: link.version, attached: Boolean(link.detached_at) },
            csrf,
          )
        : apiSend<Link>(
            "POST",
            base,
            {
              publication_id: asset.id,
              local_label: asset.safe_name,
              request_key: `library-${asset.id}`,
            },
            csrf,
          );
    },
    onSettled: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: linksKey }),
        client.invalidateQueries({ queryKey: ["public-library", projectId] }),
      ]),
  });
  return (
    <section className="df-asset-library" aria-label="公共资产">
      <PageHeader title="公共资产" description="从已发布的素材中选取固定版本，在当前项目中引用。" />
      <div className="qc-asset-filters df-public-asset-filters">
        <Field>
          名称或描述
          <Input
            value={q}
            maxLength={200}
            onChange={(e) => {
              setQ(e.target.value);
              setOffset(0);
            }}
          />
        </Field>
        <Field>
          使用状态
          <Select
            value={status}
            onChange={(value) => {
              setStatus(value);
              setOffset(0);
            }}
          >
            <option value="">全部</option>
            {Object.entries(statusLabels).map(([key, label]) => (
              <option key={key} value={key}>
                {label}
              </option>
            ))}
          </Select>
        </Field>
      </div>
      {library.isPending && <p role="status">正在读取公共资产…</p>}
      {(library.isError || links.isError || change.isError) && (
        <Alert
          type="error"
          role="alert"
          showIcon
          description={String(library.error ?? links.error ?? change.error)}
        />
      )}
      {library.data?.items.length === 0 && (
        <EmptyState title={q || status ? "没有匹配的公共资产" : "尚无已发布的公共资产"} />
      )}
      <section className="df-asset-results" aria-label="已发布素材">
        <SectionHeader
          title="发布记录"
          actions={library.isSuccess ? <Badge>{library.data.total} 项素材</Badge> : undefined}
        />
        <ul className="qc-asset-grid" aria-label="公共素材列表">
          {library.data?.items.map((asset) => {
            const link = links.data?.get(asset.id);
            const attached = Boolean(link && !link.detached_at);
            const previews = asset.items.filter((item) => item.preview_available);
            const expanded = opened === asset.id;
            return (
              <li className="qc-asset-card" key={asset.id}>
                <div className="qc-asset-card-body">
                  <header>
                    <strong>{asset.safe_name}</strong>
                    <span>
                      {assetKindLabel(asset.kind)} · {statusLabels[asset.status] ?? asset.status}
                      {Number.isSafeInteger(asset.revision) ? ` · 发布版本 ${asset.revision}` : ""}
                    </span>
                  </header>
                  {asset.safe_description && <p>{asset.safe_description}</p>}
                  {attached && link && link.availability === "available" && asset.usable && (
                    <Button tone="ghost" onClick={() => setVariant({ asset, link })}>
                      创建项目变体
                    </Button>
                  )}
                  {attached && <Badge>当前项目已引用</Badge>}
                  {!!asset.style_labels?.length && (
                    <div className="qc-asset-tags">
                      {asset.style_labels.map((label) => (
                        <Badge key={label}>{label}</Badge>
                      ))}
                    </div>
                  )}
                  {asset.usable && previews.length > 0 && (
                    <Button
                      aria-expanded={expanded}
                      onClick={() => setOpened(expanded ? null : asset.id)}
                    >
                      {expanded ? "收起预览" : "预览素材"}
                    </Button>
                  )}
                  {asset.usable && expanded && previews.length > 0 && (
                    <section className="df-public-asset-previews" aria-label="发布内容预览">
                      {previews.map((item) => (
                        <MediaPreview
                          key={item.id}
                          publication={asset}
                          item={item}
                          projectId={projectId}
                          link={link}
                        />
                      ))}
                    </section>
                  )}
                  <Button
                    disabled={!links.isSuccess || change.isPending || (!attached && !asset.usable)}
                    onClick={() => change.mutate({ asset, link })}
                  >
                    {attached ? "解除项目引用" : link ? "重新引用到项目" : "引用到当前项目"}
                  </Button>
                </div>
              </li>
            );
          })}
        </ul>
      </section>
      {variant && (
        <PublicVariantForm
          projectId={projectId}
          asset={variant.asset}
          link={variant.link}
          onClose={() => setVariant(null)}
        />
      )}
      {(offset > 0 || library.data?.next_offset != null) && (
        <nav aria-label="公共资产分页">
          <Button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - pageSize))}>
            上一页
          </Button>
          <Button
            disabled={library.data?.next_offset == null}
            onClick={() => {
              if (library.data?.next_offset != null) setOffset(library.data.next_offset);
            }}
          >
            下一页
          </Button>
        </nav>
      )}
    </section>
  );
}

import type { ResearchExcerptPreview } from "../../shared/researchExcerpts";

export function ResearchExcerptPreviewCard({ preview }: { preview: ResearchExcerptPreview }) {
  return (
    <section aria-label="本次发送的完整原文">
      <p>
        用途：仅比较选段，不启动制作。处理位置：
        {preview.processing_location === "local" ? "已登记的本地连接" : "外部模型"}。
      </p>
      <p>
        接收方：{preview.destination_host} · {preview.model_id}
      </p>
      <p>只发送本条问题和下面完整选段，不附研究正文、其他原文或历史对话。</p>
      <ol>
        {preview.passages.map(({ citation, text }) => (
          <li key={citation.chunk_id}>
            <p>
              {citation.title}
              {preview.passages.some(
                ({ citation: other }) =>
                  other.title === citation.title && other.doc_id !== citation.doc_id,
              ) && ` · 资料 ${citation.doc_id.slice(-6)}`}{" "}
              · {citation.locator}
            </p>
            <blockquote className="pre-wrap">{text}</blockquote>
          </li>
        ))}
      </ol>
    </section>
  );
}

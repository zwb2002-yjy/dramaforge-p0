import type { ExtractionSummary } from "./api";

// The API keeps its diagnostic codes; the reader only explains outcomes it recognizes.
const FAILURE_GUIDANCE: Record<string, string> = {
  source_format_unsupported: "当前不支持这种格式。请将原件另存为支持的格式后再上传。",
  source_format_mismatch: "文件内容与文件名的格式不符。请重新导出原件，不要只改文件后缀。",
  source_encoding_unsupported: "无法读取文字编码。请将原件另存为 UTF-8 后再上传。",
  source_binary_content: "文件内容不是可读取的纯文本。请核对原件的实际格式。",
  source_no_text: "没有提取到文字。请核对原件内容。",
  source_table_invalid: "这份表格无法读取。请用表格软件打开并另存后重新上传。",
  source_xlsx_invalid: "这份 XLSX 表格无法读取。请用表格软件打开并另存后重新上传。",
  source_xlsx_unsafe_xml: "无法安全读取这份 XLSX 表格。请提供重新导出的副本。",
  source_docx_invalid: "这份 DOCX 文档无法读取。请用原应用打开并另存后重新上传。",
  source_docx_structure_unsupported:
    "文档含有当前无法读取的结构。可另存不含该结构的副本，或导出为纯文本。",
  source_docx_unsafe_xml: "无法安全读取这份 DOCX 文档。请提供重新导出的副本。",
  source_pdf_invalid: "这份 PDF 无法读取。请检查原件能否打开，或重新导出后上传。",
  source_pdf_encrypted: "这份 PDF 受密码保护。请提供有权使用且无需密码的副本。",
  source_pdf_no_text_layer: "没有在这份 PDF 中读到文字。请核对扫描清晰度，或上传带有文字的副本。",
  source_pdf_page_limit: "PDF 页数超过处理上限。可分成较小的 PDF 后分别上传。",
  source_pdf_raster_limit: "需要识别的 PDF 扫描页超过处理上限。可分成较小的 PDF 后分别上传。",
  source_pdf_render_failed: "本机未能读取 PDF 的页面图像。请核对原件能否打开。",
  source_image_invalid: "这张图片无法读取。请检查原件或重新导出图片后再上传。",
  source_ocr_failed: "本机未能完成文字识别。请核对原件清晰度，或请管理员检查本地处理功能。",
  source_media_invalid: "文件中没有可读取的所需音频或视频。请检查原件能否播放。",
  source_media_decode_failed: "本机未能解码音频或视频。请检查原件能否播放，或重新导出。",
  source_asr_failed: "本机未能完成语音转写。请核对原件，或请管理员检查本地转写功能。",
  source_media_dimensions_limit: "视频画面尺寸超过处理上限。可降低分辨率后重新上传。",
  source_duration_limit: "音频或视频时长超过处理上限。可分成较短的片段后上传。",
  source_size_limit: "文件大小超过处理上限。可保存较小的副本后重新上传。",
  source_content_limit: "文件内容超过本次处理上限。可分成较小的文件后分别上传。",
  source_processor_unavailable: "所需的本地处理功能不可用。请联系管理员核对后再重试。",
  source_model_identity_mismatch: "本地转写组件与配置不符。请联系管理员核对后再重试。",
  source_profile_legacy: "旧的解析任务没有当前处理设置。请重新发起本地解析。",
  source_profile_drift: "本地处理设置已变化。请按当前设置重新发起解析。",
  source_block_receipt_invalid: "上次留下的解析记录无法核对。请重新发起本地解析。",
  source_block_incomplete: "本次没有完成全部处理。可以重试这份资料。",
  source_processing_failed: "本机未能完成本次解析。可先重试，仍失败时请联系管理员。",
  source_cancelled: "本次本地解析已取消。需要时可以重新发起。",
};

export function sourceFailureGuidance(code: string | null | undefined): string {
  return code && Object.hasOwn(FAILURE_GUIDANCE, code)
    ? FAILURE_GUIDANCE[code]
    : "未能确定原因。请核对原件；仍无法解析时，请联系管理员。";
}

const LIMITATION_COPY = [
  ["no_speech_detected", "未识别到语音，未生成转写文本。"],
  ["no_audio_track", "未发现音轨，未进行语音转写。"],
  ["frame_ocr_unavailable", "保留了取样画面，但本次未进行画面文字识别。"],
  ["no_ocr_text", "保留了图片的位置，但未识别出文字。"],
] as const;

export function sourceCoverageCopy(
  coverage: ExtractionSummary["coverage"],
  pdfOcrAvailable: boolean | undefined,
): { label: string; notices: string[] } {
  const notices: string[] = [];
  const omitted = coverage.omitted_units;
  if (
    coverage.complete === false &&
    typeof omitted === "number" &&
    Number.isInteger(omitted) &&
    omitted > 0
  ) {
    if (
      Array.isArray(coverage.omitted_reasons) &&
      coverage.omitted_reasons.includes("page_without_text_layer")
    ) {
      const pages = coverage.omitted_page_numbers;
      const total = coverage.units_total;
      const pageLabel =
        Array.isArray(pages) &&
        pages.length === omitted &&
        typeof total === "number" &&
        pages.every((page) => Number.isInteger(page) && page > 0 && page <= total)
          ? `第 ${pages.join("、")} 页`
          : `有 ${omitted} 页`;
      notices.push(`${pageLabel}没有读到文字，已读取的文字仍保留。请核对原件。`);
      if (pdfOcrAvailable === false) {
        notices.push("本机当前无法识别 PDF 扫描页上的文字。需要时可联系管理员核对本地组件。");
      }
    } else {
      notices.push(`${omitted} 个处理单元未覆盖，请核对原件。`);
    }
  }
  const limitations = coverage.limitations;
  if (Array.isArray(limitations)) {
    for (const [key, message] of LIMITATION_COPY) {
      if (limitations.includes(key)) notices.push(message);
    }
  }
  return {
    label: coverage.complete === true ? "完整" : coverage.complete === false ? "部分" : "未确认",
    notices,
  };
}

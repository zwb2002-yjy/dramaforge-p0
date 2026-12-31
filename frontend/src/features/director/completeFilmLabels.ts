export const filmStepNames: Record<string, string> = {
  apply_story: "建立故事与镜头",
  generate_media: "生成计划中的素材",
  adopt_media: "检查并选用候选",
  save_edit: "保存剪辑与字幕",
  queue_export: "渲染成片",
  deliver: "核验并交付文件",
};

export const filmStepWaitReasons: Record<string, string> = {
  FILM_EDIT_FORK_STALE: "选定的原剪辑已变化，请重新选择原版并确认新方案。",
  COMPLETE_FILM_LAST_FRAME_NOT_READY: "请先采用故事、给同一镜头保存一张尾帧，再重新确认方案。",
  COMPLETE_FILM_VOICE_DURATION_MISMATCH: "新配音长于片段，请调整片段时长并重新确认方案。",
};

export function filmVoiceMismatchText(receipt: Record<string, unknown> | null | undefined) {
  const mismatch = receipt?.voice_duration_mismatch;
  if (typeof mismatch !== "object" || mismatch === null) return null;
  const { voice_duration_seconds: voice, clip_duration_seconds: clip } = mismatch as Record<
    string,
    unknown
  >;
  if (
    typeof voice !== "number" ||
    typeof clip !== "number" ||
    !Number.isFinite(voice) ||
    clip <= 0 ||
    !(voice > clip)
  ) {
    return null;
  }
  const seconds = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 3 });
  return `新配音长 ${seconds.format(voice)} 秒，片段长 ${seconds.format(clip)} 秒。请调整方案后重新确认。`;
}

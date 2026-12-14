export const filmStepNames: Record<string, string> = {
  apply_story: "建立故事与镜头",
  generate_media: "生成计划中的素材",
  adopt_media: "检查并选用候选",
  save_edit: "保存剪辑与字幕",
  queue_export: "渲染成片",
  deliver: "核验并交付文件",
};

export const filmStepWaitReasons: Record<string, string> = {
  COMPLETE_FILM_VOICE_DURATION_MISMATCH: "新配音长于片段，请调整片段时长并重新确认方案。",
};

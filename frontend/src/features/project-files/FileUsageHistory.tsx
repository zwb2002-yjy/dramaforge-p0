import { useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Button, Disclosure } from "../../components/ui";
import { queryKeys } from "../../lib/queryKeys";
import { readFileUse, readFileUseImpact } from "./api";

function SourceImpact({
  projectId,
  subjectId,
  version,
}: {
  projectId: string;
  subjectId: string;
  version: number;
}) {
  const [opened, setOpened] = useState(false);
  const page = useInfiniteQuery({
    queryKey: ["source-use-impact", projectId, subjectId, version],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) => readFileUseImpact(projectId, subjectId, pageParam, signal),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    enabled: opened,
    retry: false,
  });
  const pages = page.data?.pages;
  return (
    <Disclosure title="查看使用影响" compact lazy open={opened} onOpenChange={setOpened}>
      {page.isPending && <p role="status">正在核对影响…</p>}
      {page.isError && (
        <p role="alert">
          影响读取失败。<Button onClick={() => void page.refetch()}>重试</Button>
        </p>
      )}
      {pages && (
        <>
          <p>其它项目的关联使用：{pages[0].other_project_uses_count}</p>
          {pages[0].items.length === 0 ? (
            <p>当前项目尚无使用记录。</p>
          ) : (
            <ul>
              {pages
                .flatMap((p) => p.items)
                .map((item, i) => (
                  <li key={i}>
                    {item.usage} · {item.status} · {item.id}
                  </li>
                ))}
            </ul>
          )}
        </>
      )}
      {page.hasNextPage && (
        <Button disabled={page.isFetching} onClick={() => void page.fetchNextPage()}>
          更多使用记录
        </Button>
      )}
    </Disclosure>
  );
}

export function FileUsageHistory({
  projectId,
  revisionId,
}: {
  projectId: string;
  revisionId: string;
}) {
  const [open, setOpen] = useState(false);
  const current = useQuery({
    queryKey: queryKeys.source.use(projectId, revisionId),
    queryFn: () => readFileUse(projectId, revisionId),
    enabled: open,
    retry: false,
  });
  return (
    <Disclosure title="来源使用记录" lazy open={open} onOpenChange={setOpen}>
      {current.isError && (
        <p role="alert">
          使用记录读取失败。<Button onClick={() => void current.refetch()}>重试</Button>
        </p>
      )}
      {current.data?.subject_id ? (
        <SourceImpact
          projectId={projectId}
          subjectId={current.data.subject_id}
          version={current.data.version}
        />
      ) : (
        current.isSuccess && <p>尚无使用记录。</p>
      )}
    </Disclosure>
  );
}

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useState, type ReactNode } from "react";
import { Button, Field, Input } from "./ui";
import { SESSION_EXPIRED_EVENT } from "../lib/api";
import { loginUser, type UserRead } from "../features/access/api";
import { queryKeys } from "../lib/queryKeys";
import { setRememberedProjectId, setSelectedWorkspaceId } from "../lib/navigationPreferences";

/** Keep component-local edits mounted while the same Owner renews the session. */
export function SessionRecovery({ children, live }: { children: ReactNode; live: ReactNode }) {
  const client = useQueryClient();
  const [gate, setGate] = useState<{ previousId: string | null } | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const recovering = gate !== null;
  useLayoutEffect(() => {
    // Hide existing body portals before paint without inspecting the workspace DOM.
    document.body.classList.toggle("df-session-recovery-active", recovering);
    return () => document.body.classList.remove("df-session-recovery-active");
  }, [recovering]);
  useEffect(() => {
    function expire(event: Event) {
      const old = client.getQueryData<UserRead>(queryKeys.auth.currentUser());
      const path = (event as CustomEvent<{ path: string }>).detail?.path;
      // A signed-out lobby checks /me as part of ordinary startup.
      if (
        !old &&
        (window.location.pathname === "/" || window.location.pathname === "/settings/account") &&
        path === "/api/v1/auth/me"
      )
        return;
      if (!old && window.location.pathname === "/") return;
      setGate((previous) => previous ?? { previousId: old?.id ?? null });
      if (old?.email) setEmail((current) => current || old.email);
    }
    window.addEventListener(SESSION_EXPIRED_EVENT, expire);
    return () => window.removeEventListener(SESSION_EXPIRED_EVENT, expire);
  }, [client]);
  const login = useMutation({
    mutationFn: () => loginUser(email.trim(), password),
    retry: false,
    onSuccess: async (user) => {
      setPassword("");
      if (!gate?.previousId || gate.previousId !== user.id) {
        await client.cancelQueries();
        client.clear();
        setSelectedWorkspaceId(null);
        setRememberedProjectId(null);
        window.location.replace(gate?.previousId ? "/" : window.location.href);
        return;
      }
      client.setQueryData(queryKeys.auth.currentUser(), user);
      await client.invalidateQueries({ type: "active" });
      setGate(null);
    },
  });
  return (
    <>
      {!gate && live}
      <div hidden={!!gate} style={!gate ? { display: "contents" } : undefined}>
        {children}
      </div>
      {gate && (
        <main className="df-page df-session-recovery" aria-label="恢复登录">
          <h1>{gate.previousId ? "登录已过期" : "请登录工作台"}</h1>
          <p>
            {gate.previousId
              ? "请重新登录以读取最新状态，再决定是否继续刚才的操作。"
              : "登录后将重新打开当前页面。"}
          </p>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (!login.isPending) login.mutate();
            }}
          >
            <Field>
              <span>邮箱</span>
              <Input
                type="email"
                autoComplete="username"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </Field>
            <Field>
              <span>密码</span>
              <Input
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </Field>
            <Button type="submit" disabled={login.isPending || !email.trim() || !password}>
              重新登录
            </Button>
          </form>
          {login.isError && <p role="alert">登录失败，请核对账号和密码或检查网络连接。</p>}
          {!gate.previousId && <a href="/">前往首页</a>}
        </main>
      )}
    </>
  );
}

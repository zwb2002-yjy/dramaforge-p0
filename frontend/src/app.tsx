import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider } from "@tanstack/react-router";
import { useSyncExternalStore } from "react";

import { SessionRecovery } from "./components/SessionRecovery";
import { ProductionFactsSse } from "./components/sse/ProductionFactsSse";
import { getSelectedWorkspaceId, subscribeSelectedWorkspaceId } from "./lib/navigationPreferences";
import { router } from "./router";
import { UiProvider } from "./components/ui/UiProvider";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
    },
    // Explicit writes fail in the context where the user requested them.
    // Reconnecting must not flush a paused Save/Formal/Generate/Export command.
    mutations: {
      networkMode: "always",
      retry: false,
    },
  },
});

function LiveProductionFacts() {
  const workspaceId = useSyncExternalStore(
    subscribeSelectedWorkspaceId,
    getSelectedWorkspaceId,
    () => null,
  );
  return <ProductionFactsSse workspaceId={workspaceId} />;
}

export function App() {
  return (
    <UiProvider>
      <QueryClientProvider client={queryClient}>
        <SessionRecovery live={<LiveProductionFacts />}>
          <RouterProvider router={router} />
        </SessionRecovery>
      </QueryClientProvider>
    </UiProvider>
  );
}

import { rootRoute } from "./routes/__root";
import { indexRoute } from "./routes/index";
import { knowledgeRoute } from "./routes/knowledge";
import { projectRoute } from "./routes/projects.$projectId";

export const routeTree = rootRoute.addChildren([indexRoute, knowledgeRoute, projectRoute]);

"""One-shot trusted key provisioning. No upstream requests and no secret output."""

import hashlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request

CHAT_DATA_ROUTES = ["/v1/models", "/models", "/v1/chat/completions", "/chat/completions"]
DATA_ROUTES = [*CHAT_DATA_ROUTES, "/utils/dramaforge/context-check"]
EMBEDDING_ROUTES = ["/v1/embeddings", "/embeddings", "/utils/dramaforge/embedding"]
# 1.96.0 virtual-key auth supports prefix matching, not {model_id} templates.
# Keep this within model management; the proxy policy constrains mutations.
ADMIN_ROUTES = ["/model/*"]
MANAGER_USER = "dramaforge-model-manager"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def main():
    master = os.environ.get("LITELLM_MASTER_KEY", "")
    data_key = os.environ.get("LITELLM_API_KEY", "")
    admin_key = os.environ.get("LITELLM_MODEL_ADMIN_KEY", "")
    if not all((master, data_key, admin_key)):
        print("LLM service keys not configured; model management remains unavailable")
        return
    if len({master, data_key, admin_key}) != 3:
        raise RuntimeError("management, data and master credentials must be distinct")
    root = os.environ.get("LITELLM_BOOTSTRAP_PROXY_URL", "http://127.0.0.1:4000").rstrip("/")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    embedding_enabled = all(
        os.environ.get(name, "").strip()
        for name in ("LITELLM_EMBEDDING_MODEL", "LITELLM_EMBEDDING_REVISION")
    )
    data_routes = [*DATA_ROUTES, *EMBEDDING_ROUTES] if embedding_enabled else DATA_ROUTES

    def call(path, body=None):
        request = urllib.request.Request(root + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + master})
        try:
            with opener.open(request, timeout=20) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            # Do not log body/headers: the management API can return secret material.
            return exc.code, None

    for key, routes, alias, user_id in (
        (data_key, data_routes, "dramaforge-data", None),
        (admin_key, ADMIN_ROUTES, "dramaforge-model-admin", MANAGER_USER),
    ):
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        query = urllib.parse.urlencode({"key_hash": key_hash, "return_full_object": "true"})
        status, listed = call("/key/list?" + query)
        if status != 200 or not isinstance(listed, dict):
            raise RuntimeError("cannot verify service key metadata")
        rows = listed.get("keys", [])
        if rows:
            permitted = [set(routes)]
            if user_id is None:
                base_routes = [set(DATA_ROUTES), set(CHAT_DATA_ROUTES)]
                embedded_routes = [base | set(EMBEDDING_ROUTES) for base in base_routes]
                permitted = [*base_routes, *embedded_routes]
                current = set(rows[0].get("allowed_routes") or [])
                if (
                    embedding_enabled and len(rows) == 1 and current in base_routes
                    and rows[0].get("key_alias") == alias + "-" + key_hash[:12]
                    and rows[0].get("user_id") is None
                ):
                    updated = sorted(current | set(EMBEDDING_ROUTES))
                    status, _ = call("/key/update", {"key": key, "allowed_routes": updated})
                    if status != 200:
                        raise RuntimeError("cannot extend the managed data key to embeddings")
                    status, listed = call("/key/list?" + query)
                    rows = listed.get("keys", []) if status == 200 and isinstance(listed, dict) else []
                    if len(rows) != 1 or set(rows[0].get("allowed_routes") or []) != set(updated):
                        raise RuntimeError("embedding routes were not verified on the data key")
            if len(rows) != 1 or set(rows[0].get("allowed_routes") or []) not in permitted:
                raise RuntimeError("existing service key permissions require operator review")
            if user_id is not None and rows[0].get("user_id") != user_id:
                raise RuntimeError("model management key has an unexpected owner")
            continue
        if user_id:
            status, _ = call("/user/new", {"user_id": user_id, "user_role": "proxy_admin",
                                           "auto_create_key": False})
            if status not in (200, 409):
                raise RuntimeError("cannot provision the model-management service identity")
            if status == 409:
                status, existing = call("/user/info?" + urllib.parse.urlencode({"user_id": user_id}))
                if status != 200 or existing.get("user_info", existing).get("user_role") != "proxy_admin":
                    raise RuntimeError("existing management service identity requires operator review")
        status, _ = call("/key/generate", {"key": key, "key_alias": alias + "-" + key_hash[:12], "user_id": user_id,
                                          "key_type": "default", "models": [],
                                          "allowed_routes": routes})
        if status != 200:
            raise RuntimeError("key provisioning outcome requires metadata verification; not retried")
    print("Restricted model-management and data service keys verified")


if __name__ == "__main__":
    main()

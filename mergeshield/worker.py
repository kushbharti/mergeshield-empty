"""Loads ONE revision of the app in its own process and probes it anonymously."""
import importlib
import inspect
import json
import os
import re
import sys

DOCS = {"/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]  # DELETE runs last


def norm(path):
    return re.sub(r"\{[^}]*\}", "{}", path)


def location(func, root):
    try:
        func = inspect.unwrap(func)
        return os.path.relpath(inspect.getsourcefile(func), root), inspect.getsourcelines(func)[1]
    except (TypeError, OSError, ValueError):
        return None, None


def main(job_file, out_file):
    with open(job_file, encoding="utf-8") as f:
        job = json.load(f)
    cfg, root = job["config"], os.getcwd()
    sys.path.insert(0, root)
    from fastapi import routing
    from fastapi.testclient import TestClient

    module, _, name = cfg["app"].partition(":")
    app = getattr(importlib.import_module(module), name)
    routes, unsupported = {}, []
    walk = getattr(routing, "iter_route_contexts", None)  # older FastAPI flattens routers itself
    for ctx in walk(app.routes) if walk else app.routes:
        route = getattr(ctx, "original_route", ctx)
        if isinstance(route, routing.APIRoute):
            for m in ctx.methods & set(METHODS):
                file, line = location(route.endpoint, root)
                routes[f"{m} {norm(ctx.path)}"] = {"path": ctx.path, "file": file, "line": line}
        elif ctx.path not in DOCS:
            unsupported.append(getattr(ctx, "path", None) or type(route).__name__)

    wanted = job["routes"] or {k: v["path"] for k, v in routes.items()}
    results = {}
    with TestClient(app, raise_server_exceptions=False) as client:  # runs lifespan
        for key in sorted(wanted, key=lambda k: (METHODS.index(k.split()[0]), k)):
            method, path = key.split()[0], wanted[key]
            if key in cfg["exclude"] or f"{method} {path}" in cfg["exclude"]:
                continue
            url = re.sub(r"\{([^}:]+)[^}]*\}",
                         lambda g: str(cfg["path_params"].get(g[1], 1)), path)
            client.cookies.clear()
            body = cfg["bodies"].get(f"{method} {path}")
            results[key] = client.request(method, url, json=body, follow_redirects=False).status_code
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump({"routes": routes, "results": results, "unsupported": unsupported}, f)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])

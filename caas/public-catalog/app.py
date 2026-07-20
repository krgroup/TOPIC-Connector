import hashlib
import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.getenv("EITEL_CATALOG_CONFIG", "/app/config/connectors.yaml"))
TIMEOUT_SECONDS = float(os.getenv("EITEL_CATALOG_TIMEOUT_SECONDS", "8"))
CACHE_SECONDS = float(os.getenv("EITEL_CATALOG_CACHE_SECONDS", "0"))
PUBLIC_BASE_URL = os.getenv("EITEL_CATALOG_PUBLIC_BASE_URL", "/catalog").strip().rstrip("/") or "/catalog"

SAFE_ASSET_FIELDS = {
    "assetId",
    "assetName",
    "description",
    "keywords",
    "visibility",
    "ownerName",
    "ownerEmail",
    "publisherName",
    "publisherEmail",
    "createdBy",
    "policyId",
    "policyVersion",
    "policySha256",
    "contractDefId",
    "updatedAt",
}

app = FastAPI(title="EITEL Public Catalog", version="1.0.0")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.mount("/catalog/static", StaticFiles(directory=APP_DIR / "static"), name="catalog-static")

_cache: dict[str, Any] = {"timestamp": 0.0, "payload": None}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        return {}
    return data


def _connector_auth_headers(connector: dict[str, Any]) -> dict[str, str]:
    token_envs = [
        str(connector.get("authTokenEnv") or "").strip(),
        str(connector.get("fallbackAuthTokenEnv") or "").strip(),
    ]
    token = ""
    for token_env in token_envs:
        token = os.getenv(token_env, "").strip() if token_env else ""
        if token:
            break
    if not token:
        return {}
    return {
        "x-local-assets-token": token,
        "x-api-key": token,
    }


def _fetch_json(url: str, connector: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    try:
        headers = {
            "Accept": "application/json",
            "User-Agent": "EITEL-Public-Catalog/1.0",
        }
        if connector:
            headers.update(_connector_auth_headers(connector))
        req = urllib.request.Request(
            url,
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            body = resp.read().decode("utf-8")
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            return parsed, None
        return {"items": parsed if isinstance(parsed, list) else []}, None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return None, str(exc)


def _check_health(url: str, connector: dict[str, Any] | None = None) -> tuple[bool, str | None]:
    if not url:
        return False, "health URL not configured"
    try:
        headers = {"User-Agent": "EITEL-Public-Catalog/1.0"}
        if connector:
            headers.update(_connector_auth_headers(connector))
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return 200 <= int(resp.status) < 400, None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)


def _as_keywords(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if not value:
        return []
    return [part.strip() for part in str(value).replace(";", ",").split(",") if part.strip()]


def _credential_subject(vp_data: dict[str, Any] | None) -> dict[str, Any]:
    vcs = vp_data.get("verifiableCredential", []) if isinstance(vp_data, dict) else []
    if not isinstance(vcs, list):
        return {}
    for vc in vcs:
        subject = vc.get("credentialSubject") if isinstance(vc, dict) else None
        if not isinstance(subject, dict):
            continue
        if subject.get("type") == "gx:LegalParticipant" or subject.get("gx:legalName") or subject.get("legalName"):
            return subject
    return {}


def _as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if item]
    return [str(value)] if value else []


def _credential_summary(connector: dict[str, Any]) -> dict[str, Any]:
    credential_url = str(connector.get("credentialUrl") or "").strip()
    summary = {
        "participant": connector.get("name", connector.get("id", "")),
        "identifier": "",
        "declaredConnector": "",
        "type": "",
    }
    if not credential_url:
        return summary
    data, error = _fetch_json(credential_url)
    if error or data is None:
        return summary
    subject = _credential_subject(data)
    summary["participant"] = (
        subject.get("gx:legalName")
        or subject.get("legalName")
        or subject.get("name")
        or subject.get("id")
        or subject.get("@id")
        or summary["participant"]
    )
    summary["identifier"] = subject.get("id") or subject.get("@id") or ""
    summary["declaredConnector"] = ", ".join(_as_list(subject.get("conector:id")))
    summary["type"] = subject.get("type") or ""
    return summary


def _sanitize_asset(raw: dict[str, Any], connector: dict[str, Any], access_form: str) -> dict[str, Any]:
    safe = {field: raw.get(field, "") for field in SAFE_ASSET_FIELDS}
    safe["keywords"] = _as_keywords(safe.get("keywords"))
    safe["providerId"] = connector.get("id", "")
    safe["providerName"] = connector.get("name", connector.get("id", ""))
    safe["providerOrganization"] = connector.get("organization", "")
    safe["credentialUrl"] = connector.get("credentialUrl", "")
    safe["credentialSummary"] = connector.get("_credentialSummary", {})
    safe["accessFormUrl"] = connector.get("accessFormUrl") or access_form
    safe["visibility"] = str(safe.get("visibility") or "unknown").lower()
    connector_id = str(connector.get("id") or "").strip()
    policy_id = str(safe.get("policyId") or "").strip()
    if connector_id and policy_id:
        connector_path = urllib.parse.quote(connector_id, safe="")
        policy_path = urllib.parse.quote(policy_id, safe="")
        safe["policyApiUrl"] = f"{PUBLIC_BASE_URL}/api/policies/{connector_path}/{policy_path}"
        safe["policyUrl"] = f"{safe['policyApiUrl']}/view"
        version = str(safe.get("policySha256") or "").strip().lower()
        if version:
            safe["policyVersionUrl"] = f"{PUBLIC_BASE_URL}/api/policies/{connector_path}/{policy_path}/versions/{version}"
    return safe


def _build_catalog(refresh: bool = False) -> dict[str, Any]:
    now = time.time()
    if (
        not refresh
        and CACHE_SECONDS > 0
        and _cache.get("payload") is not None
        and now - float(_cache.get("timestamp") or 0) < CACHE_SECONDS
    ):
        return _cache["payload"]

    config = _load_config()
    access_form = str(config.get("defaultAccessFormUrl") or "").strip()
    connectors = [item for item in config.get("connectors", []) if isinstance(item, dict) and item.get("enabled", True)]
    assets: list[dict[str, Any]] = []
    connector_status: list[dict[str, Any]] = []

    for connector in connectors:
        credential_summary = _credential_summary(connector)
        connector_with_summary = {**connector, "_credentialSummary": credential_summary}
        catalog_url = str(connector.get("catalogUrl") or "").strip()
        health_url = str(connector.get("healthUrl") or "").strip()
        online, health_error = _check_health(health_url, connector)
        catalog_data, catalog_error = _fetch_json(catalog_url, connector) if catalog_url else (None, "catalog URL not configured")
        raw_items = catalog_data.get("items", []) if isinstance(catalog_data, dict) else []
        if not isinstance(raw_items, list):
            raw_items = []

        connector_status.append(
            {
                "id": connector.get("id", ""),
                "name": connector.get("name", connector.get("id", "")),
                "organization": connector.get("organization", ""),
                "online": bool(online),
                "assetCount": len(raw_items),
                "lastChecked": _utc_now(),
                "healthError": health_error,
                "catalogError": catalog_error,
                "credentialUrl": connector.get("credentialUrl", ""),
                "credentialSummary": credential_summary,
            }
        )

        for raw in raw_items:
            if isinstance(raw, dict):
                assets.append(_sanitize_asset(raw, connector_with_summary, access_form))

    payload = {
        "title": config.get("title", "EITEL Public Catalog"),
        "subtitle": config.get("subtitle", ""),
        "generatedAt": _utc_now(),
        "metadataOnly": True,
        "description": "This catalog exposes connector metadata only. It does not proxy data, negotiate contracts, or execute transfers.",
        "defaultAccessFormUrl": access_form,
        "connectors": connector_status,
        "assets": assets,
    }
    _cache.update({"timestamp": now, "payload": payload})
    return payload


def _find_connector(connector_id: str) -> dict[str, Any] | None:
    requested = connector_id.strip().lower()
    config = _load_config()
    connectors = config.get("connectors", [])
    if not isinstance(connectors, list):
        return None
    for connector in connectors:
        if not isinstance(connector, dict):
            continue
        if not connector.get("enabled", True):
            continue
        candidates = {
            str(connector.get("id") or "").strip().lower(),
            str(connector.get("name") or "").strip().lower(),
        }
        if requested in candidates:
            return connector
    return None


def _policy_upstream_url(connector: dict[str, Any], policy_id: str, version: str = "") -> str:
    encoded_policy = urllib.parse.quote(str(policy_id or "").strip(), safe="")
    encoded_version = urllib.parse.quote(str(version or "").strip().lower().removeprefix("sha256:"), safe="")
    template = str(connector.get("policyUrlTemplate") or "").strip()
    if template:
        return template.format(
            policyId=encoded_policy,
            version=encoded_version,
            versionPath=f"/versions/{encoded_version}" if encoded_version else "",
        )
    catalog_url = str(connector.get("catalogUrl") or "").strip()
    marker = "/asset-bundles/public"
    marker_index = catalog_url.find(marker)
    if marker_index < 0:
        return ""
    base = catalog_url[:marker_index].rstrip("/")
    url = f"{base}/policies/{encoded_policy}"
    return f"{url}/versions/{encoded_version}" if encoded_version else url


def _canonical_policy_json(policy: dict[str, Any]) -> str:
    return json.dumps(policy, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_public_policy(
    connector_id: str,
    policy_id: str,
    version: str = "",
) -> tuple[dict[str, Any] | None, str | None, int]:
    connector = _find_connector(connector_id)
    if not connector:
        return None, "Connector not configured", 404
    normalized_version = str(version or "").strip().lower().removeprefix("sha256:")
    if normalized_version and (
        len(normalized_version) != 64
        or any(char not in "0123456789abcdef" for char in normalized_version)
    ):
        return None, "Invalid policy version", 400
    upstream_url = _policy_upstream_url(connector, policy_id, normalized_version)
    if not upstream_url:
        return None, "Policy endpoint not configured", 503
    upstream, error = _fetch_json(upstream_url, connector)
    if error or upstream is None:
        return None, error or "Policy unavailable", 502
    upstream_policy_id = str(upstream.get("policyId") or "").strip()
    if upstream_policy_id != str(policy_id or "").strip():
        return None, "Policy identifier mismatch", 502
    odrl = upstream.get("odrl")
    if not isinstance(odrl, dict) or not odrl:
        return None, "Published ODRL policy is missing", 502
    canonical = _canonical_policy_json(odrl)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    declared_digest = str(upstream.get("sha256") or "").strip().lower().removeprefix("sha256:")
    if declared_digest and declared_digest != digest:
        return None, "Published policy checksum mismatch", 502
    if normalized_version and normalized_version != digest:
        return None, "Requested policy version mismatch", 502
    safe = {
        "schemaVersion": "1.0",
        "policyId": upstream_policy_id,
        "assetId": str(upstream.get("assetId") or "").strip(),
        "contractDefId": str(upstream.get("contractDefId") or "").strip(),
        "version": f"sha256:{digest}",
        "sha256": digest,
        "updatedAt": str(upstream.get("updatedAt") or "").strip(),
        "odrl": json.loads(canonical),
        "gaiaXPolicy": canonical,
    }
    return safe, None, 200


def _policy_response(connector_id: str, policy_id: str, version: str = "") -> JSONResponse:
    data, error, status = _load_public_policy(connector_id, policy_id, version)
    if data is None:
        return JSONResponse({"error": error or "Policy unavailable"}, status_code=status)
    digest = data["sha256"]
    immutable = bool(version)
    return JSONResponse(
        data,
        headers={
            "ETag": f'"sha256-{digest}"',
            "Cache-Control": (
                "public, max-age=31536000, immutable"
                if immutable
                else "public, max-age=60, must-revalidate"
            ),
            "Access-Control-Allow-Origin": "*",
        },
    )


def _policy_page_response(connector_id: str, policy_id: str) -> HTMLResponse:
    data, error, status = _load_public_policy(connector_id, policy_id)
    if data is None:
        return HTMLResponse(
            f"<h1>Pol\u00edtica no disponible</h1><p>{html.escape(error or 'Error desconocido')}</p>",
            status_code=status,
        )
    connector = _find_connector(connector_id) or {}
    title = html.escape(data["policyId"])
    provider = html.escape(str(connector.get("name") or connector_id))
    asset_id = html.escape(data.get("assetId") or "\u2014")
    contract_id = html.escape(data.get("contractDefId") or "\u2014")
    digest = html.escape(data["sha256"])
    updated_at = html.escape(data.get("updatedAt") or "\u2014")
    odrl_json = html.escape(json.dumps(data["odrl"], ensure_ascii=False, indent=2))
    connector_path = urllib.parse.quote(connector_id, safe="")
    policy_path = urllib.parse.quote(policy_id, safe="")
    api_url = f"{PUBLIC_BASE_URL}/api/policies/{connector_path}/{policy_path}"
    version_url = f"{api_url}/versions/{data['sha256']}"
    body = f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Pol\u00edtica {title} \u00b7 EITEL</title>
  <style>
    body{{margin:0;background:#f4f7fb;color:#172033;font:16px/1.5 system-ui,sans-serif}}
    main{{max-width:980px;margin:40px auto;padding:0 20px}}
    article{{background:white;border:1px solid #dce4ef;border-radius:18px;padding:28px;box-shadow:0 14px 36px #173b7014}}
    h1{{margin:0 0 6px;color:#17468b;font-size:clamp(25px,4vw,38px)}}
    .muted{{color:#667085}} dl{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}}
    dl div{{background:#f7f9fc;border-radius:10px;padding:12px}} dt{{font-size:12px;text-transform:uppercase;color:#667085}} dd{{margin:4px 0 0;overflow-wrap:anywhere}}
    pre{{overflow:auto;background:#111827;color:#e5eefb;border-radius:12px;padding:18px;font-size:13px}}
    a{{color:#17468b}} .actions{{display:flex;gap:14px;flex-wrap:wrap;margin:18px 0}}
    @media(max-width:650px){{dl{{grid-template-columns:1fr}} article{{padding:20px}}}}
  </style>
</head>
<body><main><article>
  <p class="muted">Registro p\u00fablico de pol\u00edticas EITEL \u00b7 {provider}</p>
  <h1>{title}</h1>
  <div class="actions"><a href="{api_url}">API actual</a><a href="{version_url}">Versi\u00f3n inmutable</a><a href="{PUBLIC_BASE_URL}/">Volver al cat\u00e1logo</a></div>
  <dl>
    <div><dt>Asset</dt><dd>{asset_id}</dd></div><div><dt>ContractDefinition</dt><dd>{contract_id}</dd></div>
    <div><dt>Actualizada</dt><dd>{updated_at}</dd></div><div><dt>SHA-256</dt><dd>{digest}</dd></div>
  </dl>
  <h2>Pol\u00edtica ODRL</h2><pre>{odrl_json}</pre>
</article></main></body></html>"""
    return HTMLResponse(body, headers={"Cache-Control": "public, max-age=60, must-revalidate"})


def _credential_response(connector_id: str) -> JSONResponse:
    connector = _find_connector(connector_id)
    if not connector:
        return JSONResponse({"error": "Connector not configured"}, status_code=404)
    credential_url = str(connector.get("credentialUrl") or "").strip()
    if not credential_url:
        return JSONResponse({"error": "Credential URL not configured"}, status_code=404)
    data, error = _fetch_json(credential_url, connector)
    if error or data is None:
        return JSONResponse({"error": error or "Credential unavailable"}, status_code=502)
    return JSONResponse(data)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "eitel-public-catalog"}


@app.get("/catalog/health")
def health_prefixed() -> dict[str, Any]:
    return {"ok": True, "service": "eitel-public-catalog"}


@app.get("/api/catalog")
def api_catalog(refresh: bool = Query(False)) -> JSONResponse:
    return JSONResponse(_build_catalog(refresh=refresh))


@app.get("/catalog/api/catalog")
def api_catalog_prefixed(refresh: bool = Query(False)) -> JSONResponse:
    return JSONResponse(_build_catalog(refresh=refresh))


@app.get("/api/policies/{connector_id}/{policy_id}/versions/{version}")
def api_policy_version(connector_id: str, policy_id: str, version: str) -> JSONResponse:
    return _policy_response(connector_id, policy_id, version)


@app.get("/catalog/api/policies/{connector_id}/{policy_id}/versions/{version}")
def api_policy_version_prefixed(connector_id: str, policy_id: str, version: str) -> JSONResponse:
    return _policy_response(connector_id, policy_id, version)


@app.get("/api/policies/{connector_id}/{policy_id}")
def api_policy(connector_id: str, policy_id: str) -> JSONResponse:
    return _policy_response(connector_id, policy_id)


@app.get("/catalog/api/policies/{connector_id}/{policy_id}")
def api_policy_prefixed(connector_id: str, policy_id: str) -> JSONResponse:
    return _policy_response(connector_id, policy_id)


@app.get("/api/policies/{connector_id}/{policy_id}/view", response_class=HTMLResponse)
def api_policy_page(connector_id: str, policy_id: str) -> HTMLResponse:
    return _policy_page_response(connector_id, policy_id)


@app.get("/catalog/api/policies/{connector_id}/{policy_id}/view", response_class=HTMLResponse)
def api_policy_page_prefixed(connector_id: str, policy_id: str) -> HTMLResponse:
    return _policy_page_response(connector_id, policy_id)


@app.get("/catalog/policies/{connector_id}/{policy_id}", response_class=HTMLResponse)
def policy_page(connector_id: str, policy_id: str) -> HTMLResponse:
    return _policy_page_response(connector_id, policy_id)


@app.get("/api/credential/{connector_id}")
def api_credential(connector_id: str) -> JSONResponse:
    return _credential_response(connector_id)


@app.get("/catalog/api/credential/{connector_id}")
def api_credential_prefixed(connector_id: str) -> JSONResponse:
    return _credential_response(connector_id)


@app.get("/")
def index() -> RedirectResponse:
    return RedirectResponse(url="/catalog/")


@app.get("/catalog")
def catalog_no_slash() -> RedirectResponse:
    return RedirectResponse(url="/catalog/")


@app.get("/catalog/", response_class=HTMLResponse)
def catalog_index() -> HTMLResponse:
    return HTMLResponse((APP_DIR / "static" / "index.html").read_text(encoding="utf-8"))

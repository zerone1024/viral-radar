#!/usr/bin/env python3
"""Zero-dependency Reference L2 Deep Analysis Worker CLI (`--mode mock | api | cmd`).

Compatible with both Python 3.12 (`uv run`) and system Python 3.9+ stdlib.
Never prints `WORKER_API_TOKEN` or `L2_LLM_API_KEY` in plaintext.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any


def _load_dotenv_file(env_path: str | None) -> None:
    """Load simple KEY=VALUE pairs from an env file into os.environ (without shell evaluation) ([P1-07])."""
    if not env_path:
        return
    p = Path(env_path)
    if not p.is_file():
        return
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def _build_ssl_context(ca_cert_path: str | None) -> ssl.SSLContext | None:
    if not ca_cert_path:
        return None
    p = Path(ca_cert_path)
    if not p.is_file():
        raise FileNotFoundError(f"CA certificate file not found: {ca_cert_path}")
    return ssl.create_default_context(cafile=str(p))


def _redact(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for s in sorted({x for x in secrets if x and len(x) >= 4}, key=len, reverse=True):
        out = out.replace(s, "[REDACTED]")
    return out


def _http_json(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 45.0,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b"{}"
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ViralRadar-L2Worker/1.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(body) if body.strip() else {"detail": body}
        except Exception:
            parsed = {"detail": body}
        return exc.code, parsed


def _run_mock_analysis(task: dict[str, Any]) -> dict[str, Any]:
    work = task.get("work") or {}
    title = str(work.get("title") or "未命名爆款作品")
    platform = str(work.get("platform") or "douyin")
    r_val = work.get("r_value", 0)
    m_val = work.get("m_value", 0)
    l1 = task.get("l1_analysis") or {}
    life = l1.get("life") if l1.get("life") in ("时效", "长青") else "长青"

    return {
        "hook": f"前3秒反常识切入：用具体冲突问题点破受众痛点（《{title[:32]}》）",
        "structure": "1. 反直觉结论前置 -> 2. 真实指标/案例佐证（R={0}x, M={1}） -> 3. 可直接照抄的三步执行清单".format(
            r_val, m_val
        ),
        "triggers": ["认知反差", "实用收藏价值", "低门槛可复制感"],
        "replicable_elements": [
            "开篇直接否定低效常见做法，建立注意力锚点",
            "中段把抽象经验拆成 3 个带编号的可操作动作",
            "结尾引导收藏作为行动检查单",
        ],
        "non_replicable_context": "原作者账号既有垂类粉丝信任度与历史发布时机窗口",
        "verdict_summary": f"具备高复用价值的 {platform.upper()} 爆款结构，适合跨话题迁移改写。",
        "life": life,
        "confidence": 0.9,
        "model_name": "mock-l2-worker",
        "suggested_sop": {
            "title": f"【自动沉淀】{title[:28]} · 结构模板",
            "category": "爆款结构拆解",
            "platforms": [platform],
            "life": life,
            "hook_formula": "痛点误区点名 + 反直觉确定性方案承诺",
            "structure_template": "反差钩子(0-5s) -> 核心论据对比(5-35s) -> 三步最小行动清单(35-60s)",
            "triggers": ["认知反差", "高收藏框架感"],
            "checklist": [
                "开场第一句是否砍掉了所有寒暄废话？",
                "中段是否提供了至少一个可量化对比锚点？",
                "结尾是否给出了读者今晚就能执行的下一步？",
            ],
            "anti_patterns": "切忌铺垫过长或只给结论不给可执行步骤",
            "notes": f"由 L2 参考 Worker 从作品 #{work.get('id')} 自动提炼沉淀。",
        },
    }


def _run_api_analysis(
    task: dict[str, Any],
    llm_base_url: str,
    llm_api_key: str,
    llm_model: str,
) -> dict[str, Any]:
    if not llm_api_key:
        raise RuntimeError("L2_LLM_API_KEY_unconfigured")
    sys_prompt = (
        "你是资深自媒体爆款深度拆解专家。请仅依据 <EVIDENCE> 中的作品指标、冻结基线、L1 快评与逐字稿进行五大维度拆解。\n"
        "必须输出合法 JSON 对象，严格包含字段：hook (string), structure (string), triggers (array[string]), "
        "replicable_elements (array[string]), non_replicable_context (string), verdict_summary (string), "
        "life ('时效' 或 '长青'), suggested_sop (object: title, category, platforms, life, hook_formula, "
        "structure_template, triggers, checklist, anti_patterns, notes)。"
    )
    evidence_json = json.dumps(
        {
            "work": task.get("work"),
            "frozen_snapshot": task.get("frozen_snapshot"),
            "l1_status": task.get("l1_status"),
            "l1_analysis": task.get("l1_analysis"),
            "transcript_status": task.get("transcript_status"),
            "transcript": task.get("transcript"),
        },
        ensure_ascii=False,
    )
    req_body = {
        "model": llm_model,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": f"<EVIDENCE>\n{evidence_json}\n</EVIDENCE>"},
        ],
        "temperature": 0.2,
        "max_tokens": 1500,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    url = llm_base_url.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(req_body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {llm_api_key}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=90.0) as resp:
        raw = json.loads(resp.read().decode("utf-8", errors="replace"))
    content = raw["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        lines = content.splitlines()
        content = "\n".join(lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]).strip()
    parsed = json.loads(content)
    parsed.setdefault("model_name", str(raw.get("model") or llm_model))
    return parsed


def _run_cmd_analysis(task: dict[str, Any], cmd_args: list[str]) -> dict[str, Any]:
    if not cmd_args:
        raise RuntimeError("empty_cmd_args")
    proc = subprocess.run(
        cmd_args,
        input=json.dumps(task, ensure_ascii=False),
        shell=False,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cmd_exit_{proc.returncode}:{(proc.stderr or '')[-200:]}")
    return json.loads(proc.stdout.strip())


def _resolve_secret(raw_arg: str, default_env: str) -> str:
    if raw_arg.startswith("env:"):
        return os.environ.get(raw_arg[4:], "").strip()
    if raw_arg:
        return raw_arg.strip()
    return os.environ.get(default_env, "").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Viral Radar Reference L2 Deep Analysis Worker CLI")
    parser.add_argument("--env-file", default=None, help="Optional .env file to load before reading environment variables")
    parser.add_argument("--api-base", default=None, help="Viral Radar gateway URL (e.g. https://localhost:8443 for Mode A, http://127.0.0.1:8080 for Mode C)")
    parser.add_argument("--ca-cert", default=None, help="Optional trusted CA certificate PEM path (e.g. Mode A Caddy root.crt)")
    parser.add_argument("--token", default="env:WORKER_API_TOKEN", help="Bearer token or env:VAR_NAME")
    parser.add_argument("--worker-id", default="local-ref-l2-worker")
    parser.add_argument("--mode", choices=["mock", "api", "cmd"], default="mock")
    parser.add_argument("--limit", type=int, default=2)
    parser.add_argument("--auto-create-sop", action="store_true")
    parser.add_argument("--llm-base-url", default=None)
    parser.add_argument("--llm-api-key", default="env:L2_LLM_API_KEY")
    parser.add_argument("--llm-model", default=None)
    parser.add_argument("--cmd-bin", action="append", default=[], help="Command argv element for --mode cmd (repeatable, shell=False)")
    args = parser.parse_args(argv)

    _load_dotenv_file(args.env_file)

    api_base = (args.api_base or os.environ.get("VIRAL_RADAR_SERVER") or "https://localhost:8443").strip()
    ca_cert = (args.ca_cert or os.environ.get("VIRAL_RADAR_CA_CERT") or "").strip() or None
    llm_base_url = (args.llm_base_url or os.environ.get("L2_LLM_BASE_URL") or "https://api.openai.com/v1").strip()
    llm_model = (args.llm_model or os.environ.get("L2_LLM_MODEL") or "gpt-4o").strip()

    worker_token = _resolve_secret(args.token, "WORKER_API_TOKEN")
    llm_key = _resolve_secret(args.llm_api_key, "L2_LLM_API_KEY") or os.environ.get("LLM_API_KEY", "").strip()
    secrets_to_redact = [
        worker_token,
        llm_key,
        os.environ.get("TIKHUB_API_KEY", ""),
        os.environ.get("DEEPSEEK_API_KEY", ""),
        os.environ.get("BASIC_AUTH_PASS", ""),
        os.environ.get("BASIC_AUTH_HASH", ""),
    ]

    if not worker_token:
        sys.stderr.write("ERROR: WORKER_API_TOKEN is not configured.\n")
        return 2

    try:
        ssl_ctx = _build_ssl_context(ca_cert) if api_base.lower().startswith("https://") else None
    except Exception as exc:
        sys.stderr.write(_redact(f"ERROR: invalid --ca-cert configuration: {exc}\n", secrets_to_redact))
        return 2

    http_kwargs: dict[str, Any] = {"ssl_context": ssl_ctx} if ssl_ctx is not None else {}
    base = api_base.rstrip("/")
    status_code, claim_resp = _http_json(
        "POST",
        f"{base}/api/v1/worker/l2/claim",
        worker_token,
        {"worker_id": args.worker_id, "limit": max(1, args.limit)},
        **http_kwargs,
    )
    if status_code != 200:
        sys.stderr.write(
            _redact(f"ERROR: claim failed with HTTP {status_code}: {json.dumps(claim_resp, ensure_ascii=False)}\n", secrets_to_redact)
        )
        return 1

    tasks = claim_resp.get("tasks") or []
    if not tasks:
        print(json.dumps({"claimed": 0, "reason": claim_resp.get("reason")}, ensure_ascii=False))
        return 0

    completed = 0
    failed = 0
    for task in tasks:
        qid = task["queue_id"]
        lease_token = task["lease_token"]
        try:
            if args.mode == "mock":
                result = _run_mock_analysis(task)
            elif args.mode == "api":
                result = _run_api_analysis(task, llm_base_url, llm_key, llm_model)
            else:
                result = _run_cmd_analysis(task, args.cmd_bin)

            submit_body = {
                "lease_token": lease_token,
                "hook": result["hook"],
                "structure": result["structure"],
                "triggers": result["triggers"],
                "replicable_elements": result["replicable_elements"],
                "non_replicable_context": result["non_replicable_context"],
                "verdict_summary": result.get("verdict_summary", ""),
                "life": result.get("life"),
                "confidence": result.get("confidence"),
                "model_name": result.get("model_name", f"l2-{args.mode}"),
                "auto_create_sop": bool(args.auto_create_sop),
                "suggested_sop": result.get("suggested_sop") if args.auto_create_sop else None,
            }
            sub_code, sub_resp = _http_json(
                "POST",
                f"{base}/api/v1/worker/l2/{qid}/submit",
                worker_token,
                submit_body,
                **http_kwargs,
            )
            if sub_code == 200:
                completed += 1
            else:
                failed += 1
                sys.stderr.write(
                    _redact(f"WARN: submit queue_id={qid} HTTP {sub_code}: {sub_resp}\n", secrets_to_redact)
                )
        except Exception as exc:
            failed += 1
            safe_err = _redact(f"{type(exc).__name__}:{exc}", secrets_to_redact)
            _http_json(
                "POST",
                f"{base}/api/v1/worker/l2/{qid}/fail",
                worker_token,
                {"lease_token": lease_token, "error_message": safe_err[:500]},
                **http_kwargs,
            )
            sys.stderr.write(f"WARN: task queue_id={qid} failed: {safe_err}\n")

    print(json.dumps({"claimed": len(tasks), "completed": completed, "failed": failed}, ensure_ascii=False))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

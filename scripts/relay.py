#!/usr/bin/env python3
"""
relay.py - Privacy relay: you (WorkBuddy) as the middleman for multi-AI tasks.

Flow
----
   user prompt (may contain PII)
        |
        v
   [privacy.redact]  -> store real values in local SQLite vault,
                         replace with <PII_*> placeholders
        |
        v
   fan-out to N providers (judge-routed or explicitly listed),
   each receives ONLY the sanitized prompt
        |
        v
   [organize] one model merges/dedupes/polishes the sanitized answers,
              instructed to keep every <PII_*> token verbatim
        |
        v
   [privacy.restore] swap placeholders back to real values for the owner
        |
        v
   final answer -> stdout

External AIs never see raw PII. The vault is local, git-ignored, never packaged.

Usage
-----
  # auto-route to the top-2 models for the task, then polish + restore
  python relay.py --prompt "帮我给客户张伟写封跟进邮件，电话13800138000"

  # explicit fan-out to two providers
  python relay.py --prompt "..." --providers doubao,th-flash

  # run every configured provider, skip the polish pass
  python relay.py --prompt "..." --all --no-organize

  # reuse a vault session (e.g. continue the same confidential thread)
  python relay.py --prompt "..." --session <sid>

  # vote, then fuse every answer weighted by its score instead of picking one
  python relay.py --prompt "..." --providers th-flash,doubao --vote --vote-blend

No third-party dependencies: only the Python standard library.
"""
import argparse
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from call_model import (PROVIDERS, call_openai, call_anthropic, extract_text,
                        extract_usage, call_text, effective_max_tokens, stream_text)
import privacy
import usage

try:
    import judge
except Exception:  # noqa: BLE001
    judge = None


def call_provider(provider, prompt, system, max_tokens, timeout=60,
                  use_cache=False, meter=True, session_id=None,
                  allow_fallback=True):
    """Call one provider with retry + cross-model fallback. Never raises.

    Returns a dict: text, error, usage, provider (the one that actually
    answered), model, fallback_from, retried, latency_ms, cache_hit.
    """
    out = {"text": None, "error": None, "usage": None, "provider": provider,
           "model": PROVIDERS.get(provider, ("", "", "", ""))[2],
           "fallback_from": None, "retried": False, "latency_ms": 0,
           "cache_hit": False}
    if provider not in PROVIDERS:
        out["error"] = f"unknown provider '{provider}'"
        return out
    base_url, key_env, default_model, mode = PROVIDERS[provider]
    if not os.environ.get(key_env):
        out["error"] = f"missing key {key_env}"
        return out

    if use_cache:
        _, cached = usage.cache_get(provider, default_model, system, prompt,
                                    effective_max_tokens(provider, max_tokens))
        if cached is not None:
            if meter:
                usage.record(provider, default_model, cache_hit=1, session_id=session_id)
            sys.stderr.write(f"[relay] {provider}: CACHE HIT (no API call)\n")
            out.update({"text": cached.strip(), "cache_hit": True})
            return out

    started = time.time()
    res = call_text(provider, prompt, system, None, max_tokens, None, timeout,
                    allow_fallback=allow_fallback,
                    log=lambda m: sys.stderr.write(f"[relay]   {m}\n"))
    latency = int((time.time() - started) * 1000)
    out.update({
        "text": res["text"], "error": res["error"], "usage": res["usage"],
        "provider": res["provider"], "model": res["model"],
        "fallback_from": provider if res["provider"] != provider else None,
        "retried": res["retried"], "latency_ms": latency,
    })

    if meter:
        if res["text"]:
            u = res["usage"] or {}
            usage.record(res["provider"], res["model"],
                         u.get("prompt_tokens", 0), u.get("completion_tokens", 0),
                         u.get("total_tokens", 0), session_id=session_id,
                         latency_ms=latency, fallback_from=out["fallback_from"])
            if use_cache:
                usage.cache_put(provider, default_model, system, prompt,
                                effective_max_tokens(provider, max_tokens), res["text"])
        elif res["error"]:
            usage.record(provider, default_model, session_id=session_id,
                         latency_ms=latency, error=str(res["error"])[:300])
    return out


def resolve_providers(args):
    """Return the list of providers to fan out to."""
    if args.all:
        if judge is not None:
            return sorted(judge.configured_providers())
        return [p for p, (_, env, _, _) in PROVIDERS.items() if os.environ.get(env)]
    if args.providers and args.providers != "auto":
        return [p.strip() for p in args.providers.split(",") if p.strip()]
    # auto: judge-route, take top N for the task
    if judge is not None:
        try:
            from env_loader import load_env_file
            load_env_file()
        except Exception:  # noqa: BLE001
            pass
        configured = judge.configured_providers()
        task, _ = judge.rule_classify(args.prompt)
        ranked = [p for p in judge.ROUTING.get(task, []) if p in configured]
        if not ranked:
            ranked = list(configured)
        ranked = judge.health_adjusted(ranked)
        return ranked[: args.top]
    # no judge available: use every configured provider
    return [p for p, (_, env, _, _) in PROVIDERS.items() if os.environ.get(env)]


ORGANIZE_SYSTEM = (
    "你是结果整理官。下面是一份用户请求，以及多位 AI 对同一请求的回复（已做隐私脱敏，"
    "其中 <PII_*> 是占位符，代表真实隐私信息）。请：1) 整合各路回复、去重、补全；"
    "2) 纠正明显矛盾与事实错误；3) 给出一份结构清晰、可直接使用的最终稿。"
    "严格要求：必须原样保留所有 <PII_*> 占位符，不得改写、删除或猜测其含义；"
    "不要输出任何解释，只输出整理后的最终内容。"
)

VOTE_SYSTEM = (
    "你是严格的评审员。用户会给出一个请求和多位 AI 的候选回复（已脱敏，<PII_*> 是占位符）。"
    "请按准确性、完整性、可执行性、表达质量给每份回复打 1-10 分，"
    "并严格只输出如下 JSON（不要代码块、不要解释）："
    '{"scores":[{"provider":"名字","score":9,"reason":"一句话理由"}],'
    '"best":"得分最高的 provider 名字"}'
)


def _parse_json_block(text):
    """Extract the first JSON object from a model answer (tolerates fences)."""
    import json as _json
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return _json.loads(t[start:end + 1])
    except Exception:  # noqa: BLE001
        return None


def vote(results, judge_provider, session, max_tokens, timeout=90,
         meter=True, use_cache=False):
    """Ask a judge model to score each candidate and pick the best one.

    Returns (decision, meta) where decision is
    {"best": provider, "text": answer, "scores": [...], "mean": float} or None.
    """
    ok = [r for r in results if r["text"] is not None]
    parts = [f"[{i}] {r['provider']}\n{r['text']}" for i, r in enumerate(ok, 1)]
    prompt = (
        "用户请求（已脱敏）：\n" + results[0]["sanitized_prompt"] + "\n\n"
        "候选回复：\n" + "\n\n".join(parts) + "\n\n请打分并选出最佳回复。"
    )
    res = call_provider(judge_provider, prompt, VOTE_SYSTEM, max_tokens, timeout,
                        use_cache=use_cache, meter=meter, session_id=session,
                        allow_fallback=True)
    if res["error"] or not res["text"]:
        return None, res
    data = _parse_json_block(res["text"])
    if not data:
        sys.stderr.write("[relay] vote: could not parse judge JSON; falling back\n")
        return None, res

    by_name = {}
    by_idx = {}
    for i, r in enumerate(ok, 1):
        by_name.setdefault(r["provider"], r)   # fallback may repeat a name
        by_idx[str(i)] = r
        by_idx[r["provider"]] = r
    scores = data.get("scores") or []
    best_name = data.get("best")
    chosen = by_name.get(best_name) or by_idx.get(str(best_name))
    if chosen is None:
        # tolerate "best": 2, or a name written with different case/spacing
        ranked = sorted(
            [s for s in scores if s.get("provider") in by_idx],
            key=lambda s: float(s.get("score") or 0), reverse=True)
        chosen = by_idx[ranked[0]["provider"]] if ranked else ok[0]
    numeric = [float(s.get("score") or 0) for s in scores if s.get("score") is not None]
    return {
        "best": chosen["provider"],
        "text": chosen["text"],
        "scores": scores,
        "mean": (sum(numeric) / len(numeric)) if numeric else None,
    }, res


def _score_map(scores):
    """Turn the judge's score list into {provider: 0..10 float}.

    Why clamp: the rubric is 1-10, so a model slipping "90" or a typo like
    "9/10" should not be able to hand one answer unbounded weight. Duplicate
    names (a fallback answering under another label) keep the best score.
    """
    out = {}
    for s in scores or []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("provider") or "").strip()
        if not name:
            continue
        try:
            val = float(s.get("score"))
        except (TypeError, ValueError):
            continue
        val = max(0.0, min(10.0, val))
        if name not in out or val > out[name]:
            out[name] = val
    return out


def vote_weights(results, scores):
    """Attach normalised weights to each successful answer, best first.

    Missing scores are floored to the lowest score the judge actually gave
    (or 1.0 when it gave none) so an answer the judge forgot to list still
    appears in the blend with a small share instead of vanishing. Stable
    sort keeps fan-out order for ties, making the output deterministic.
    """
    ok = [r for r in results if r.get("text") is not None]
    if not ok:
        return []
    smap = _score_map(scores)
    observed = [smap[r["provider"]] for r in ok if r["provider"] in smap]
    floor = min(observed) if observed else 1.0
    rows = []
    for idx, r in enumerate(ok):
        rows.append((r, smap.get(r["provider"], floor), idx))
    total = sum(sc for _, sc, _ in rows)
    if total <= 0:
        # Every answer scored 0 (or unparsable): equal weights beat dropping all.
        shares = [1.0 / len(rows)] * len(rows)
    else:
        shares = [sc / total for _, sc, _ in rows]
    ordered = sorted(zip(rows, shares), key=lambda x: (-x[0][1], x[0][2]))
    return [{"provider": r["provider"], "text": r["text"], "score": sc,
             "weight": w} for (r, sc, _), w in ordered]


def weighted_blend(weighted):
    """Deterministically concatenate scored answers in weight order.

    This is the zero-extra-call fallback when the organizer is skipped or
    fails: instead of dumping answers in fan-out order it reflects the
    judge's ranking, labels each share and drops zero-weight entries.
    """
    if not weighted:
        return ""
    kept = [w for w in weighted if w.get("weight", 0) > 0] or list(weighted)
    blocks = []
    for w in kept:
        pct = int(round(w["weight"] * 100))
        blocks.append(
            f"[{w['provider']} · {w['score']:g}/10 · {pct}%]\n{w['text']}")
    return "\n\n".join(blocks)


def _organize_prompt(results, weighted=None):
    """Build the organizer prompt shared by buffered and streaming paths.

    Kept in one place so the two code paths cannot drift and silently change
    what the organizer sees. `weighted` (vote_weights output) annotates each
    source with its judge score/share and asks for a weighted merge — the
    prompt is the only lever we have to make higher-scored answers dominate.
    """
    wmap = {}
    for w in weighted or []:
        wmap.setdefault(w["provider"], (w["score"], w["weight"]))
    parts = []
    for i, r in enumerate(results, 1):
        head = f"[来源{i} {r['provider']}"
        if r["provider"] in wmap:
            sc, wt = wmap[r["provider"]]
            head += f" | 评审 {sc:g}/10 · 权重 {wt * 100:.0f}%"
        head += "]"
        if r["text"] is None:
            parts.append(f"{head}（调用失败：{r['error']}）")
        else:
            parts.append(f"{head}\n{r['text']}")
    body = "\n\n".join(parts)
    guide = ""
    if wmap:
        guide = (
            "\n\n评审已按准确性、完整性、可执行性、表达质量打分并折算权重："
            "请以高分回复为主体，低分回复只用于补充遗漏或纠正错误，"
            "同一观点只保留一次，不要输出权重标签。"
        )
    return (
        "用户请求（已脱敏）：\n" + results[0]["sanitized_prompt"] + "\n\n"
        "各路 AI 回复如下：\n" + body + "\n\n请按规则整理输出最终稿。" + guide
    )


def organize(results, organizer, session, max_tokens, timeout=90,
             use_cache=False, meter=True, weighted=None):
    """Merge sanitized provider outputs into one polished answer.

    Returns (text, meta) where meta is the call_provider dict. On failure
    returns (None, meta) so the caller can fall back to raw concatenation.
    """
    prompt = _organize_prompt(results, weighted)
    res = call_provider(organizer, prompt, ORGANIZE_SYSTEM, max_tokens, timeout,
                        use_cache=use_cache, meter=meter, session_id=session,
                        allow_fallback=True)
    if res["error"]:
        sys.stderr.write(f"[relay] organizer '{organizer}' failed: {res['error']}; falling back to concat\n")
        return None, res
    # A reasoning model can return an empty body (tokens went to thinking). Treat
    # a blank answer as a failure so the caller falls back to raw concatenation.
    if not (res["text"] or "").strip():
        sys.stderr.write(f"[relay] organizer '{organizer}' returned empty body; falling back to concat\n")
        return None, res
    return res["text"], res


def stream_organize(results, organizer, session, max_tokens, timeout=90,
                    no_restore=False, out=None, err=None):
    """Stream the organizer pass live, restoring placeholders chunk by chunk.

    Workers still run buffered because the organizer needs every complete
    answer; the merge pass is usually the longest single generation, so that
    is the part worth streaming. Placeholders can be split across SSE chunks,
    hence StreamRestorer rather than a naive string replace.

    Returns (text, meta). text is None only if no chunk arrived at all (the
    caller then falls back to the buffered organize()). If the stream breaks
    after some output was already printed, the partial text is returned with
    meta["error"] set so the caller does not print a second, complete copy.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    prompt = _organize_prompt(results)
    restorer = None if no_restore else privacy.StreamRestorer(session)
    provider_meta = PROVIDERS.get(organizer, ("", "", "", ""))
    meta = {"provider": organizer, "model": provider_meta[2],
            "error": None, "latency_ms": 0}
    raw_chunks = []
    shown = []
    started = time.time()

    def _flush_restorer():
        if restorer is None:
            return
        tail = restorer.flush()
        if tail:
            out.write(tail)
            out.flush()
            shown.append(tail)

    try:
        for chunk in stream_text(organizer, prompt, ORGANIZE_SYSTEM, None,
                                 max_tokens, None, timeout):
            if not chunk:
                continue
            raw_chunks.append(chunk)
            piece = chunk if restorer is None else restorer.feed(chunk)
            if piece:
                out.write(piece)
                out.flush()
                shown.append(piece)
        if not raw_chunks:
            meta["error"] = "empty body"
            meta["latency_ms"] = int((time.time() - started) * 1000)
            err.write(f"[relay] organizer '{organizer}' streamed empty body; "
                      "falling back to buffered organize\n")
            return None, meta
        _flush_restorer()
    except Exception as e:  # noqa: BLE001
        meta["error"] = f"{type(e).__name__}: {e}"
        meta["latency_ms"] = int((time.time() - started) * 1000)
        try:
            _flush_restorer()
        except Exception:  # noqa: BLE001
            pass
        if not raw_chunks:
            err.write(f"[relay] organizer '{organizer}' stream failed: "
                      f"{meta['error']}; falling back to buffered organize\n")
            return None, meta
        err.write(f"[relay] organizer '{organizer}' stream interrupted: "
                  f"{meta['error']}\n")
        return "".join(shown), meta

    meta["latency_ms"] = int((time.time() - started) * 1000)
    return "".join(shown), meta


def _rec(provider, model, usage_dict, cache_hit=False, fallback_from=None,
         latency_ms=0):
    """Build one summary record from a provider call."""
    pt = ct = tt = 0
    if usage_dict:
        pt, ct, tt = (usage_dict["prompt_tokens"], usage_dict["completion_tokens"],
                      usage_dict["total_tokens"])
    cost = usage.estimate_cost(provider, model, pt, ct) if not cache_hit else 0.0
    return {"provider": provider, "model": model, "pt": pt, "ct": ct, "tt": tt,
            "cost": cost, "hit": cache_hit, "fallback_from": fallback_from,
            "latency_ms": latency_ms}


def _usage_summary(records):
    """Render a per-run usage + cost summary block (for stderr)."""
    lines = ["[relay] === usage (this run) ==="]
    tot_pt = tot_ct = tot_tt = tot_cost = tot_hits = 0
    for r in records:
        tag = " [cache]" if r["hit"] else ""
        if r.get("fallback_from"):
            tag += f" [fallback from {r['fallback_from']}]"
        cost_s = "n/a" if r["cost"] is None else f"¥{r['cost']:.4f}"
        ms = f" {r['latency_ms']}ms" if r.get("latency_ms") else ""
        lines.append(
            f"[relay]   {r['provider']:<12}({r['model']}) "
            f"{r['pt']+r['ct']} tok, est {cost_s}{ms}{tag}"
        )
        tot_pt += r["pt"]; tot_ct += r["ct"]; tot_tt += r["tt"]
        if r["cost"] is not None:
            tot_cost += r["cost"]
        tot_hits += 1 if r["hit"] else 0
    lines.append(
        f"[relay]   TOTAL: {len(records)} calls, {tot_tt} tokens "
        f"(in {tot_pt}/out {tot_ct}), est ¥{tot_cost:.4f}"
        + (f", {tot_hits} cache hit(s)" if tot_hits else "")
    )
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description="Privacy relay: redact -> multi-AI -> organize -> restore.")
    ap.add_argument("--prompt", required=True, help="user prompt (may contain PII)")
    ap.add_argument("--providers", default="auto",
                    help="comma-separated providers, 'auto' (judge top-N), or use --all")
    ap.add_argument("--all", action="store_true", help="fan out to every configured provider")
    ap.add_argument("--top", type=int, default=2, help="auto mode: how many top providers to use")
    ap.add_argument("--organizer", default="th-deepseek",
                    help="provider used to merge/polish the answers (default th-deepseek, a stronger reasoning model)")
    ap.add_argument("--no-organize", action="store_true", help="skip the polish pass, just concat")
    ap.add_argument("--no-restore", action="store_true", help="keep <PII_*> placeholders in output")
    ap.add_argument("--strict", action="store_true", help="heuristic name/address redaction")
    ap.add_argument("--custom", help="extra terms to force-redact (comma-separated)")
    ap.add_argument("--session", help="reuse an existing vault session id")
    ap.add_argument("--max-tokens", type=int, default=2048)
    ap.add_argument("--system", default=None, help="system prompt for the worker providers")
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--cache", action="store_true",
                    help="cache identical requests locally to save quota")
    ap.add_argument("--no-meter", action="store_true",
                    help="do not record token usage into usage.db")
    ap.add_argument("--no-fallback", action="store_true",
                    help="do not switch to a backup provider when one fails")
    ap.add_argument("--stream", action="store_true",
                    help="stream answers live (needs --no-organize; ignores cache)")
    ap.add_argument("--vote", action="store_true",
                    help="score every answer with the judge model and return the best one")
    ap.add_argument("--vote-blend", action="store_true",
                    help="implies --vote: fuse all answers weighted by their scores "
                         "instead of returning only the best one")
    args = ap.parse_args()

    # Optional retention sweep so usage.db cannot grow forever.
    usage_ttl = int(os.environ.get("AI_ROUTER_USAGE_TTL_DAYS", "0") or 0)
    if usage_ttl:
        dropped_calls, dropped_cache = usage.expire(usage_ttl)
        if dropped_calls or dropped_cache:
            sys.stderr.write(
                f"[relay] swept {dropped_calls} usage row(s) / {dropped_cache} "
                f"cache entr(ies) older than {usage_ttl}d\n")

    # 1) redact into the local vault
    red = privacy.redact(args.prompt, args.session, args.custom, args.strict)
    session = red["session_id"]
    sys.stderr.write(
        f"[relay] privacy: session={session} redacted={red['count']} "
        f"breakdown={red['breakdown']}\n"
    )
    sanitized = red["text"]

    # 2) fan out
    providers = resolve_providers(args)
    sys.stderr.write(f"[relay] fan-out to: {providers}\n")

    # 2b) worker streaming mode: each worker answer prints live. Only valid
    # with --no-organize; when an organizer is enabled the workers must still
    # be buffered (it needs their full text), and the organizer pass itself is
    # streamed after the fan-out below.
    if args.stream and args.no_organize:
        if args.cache:
            sys.stderr.write("[relay] --cache is ignored while streaming\n")
        streamed = 0
        for p in providers:
            if p not in PROVIDERS:
                sys.stderr.write(f"[relay] skip unknown provider '{p}'\n")
                continue
            sys.stderr.write(f"[relay] streaming from {p} ...\n")
            sys.stdout.write(f"===== {p} =====\n")
            restorer = None if args.no_restore else privacy.StreamRestorer(session)
            started = time.time()
            ok_stream = True
            try:
                for chunk in stream_text(p, sanitized, args.system, None,
                                         effective_max_tokens(p, args.max_tokens),
                                         None, args.timeout):
                    out = chunk if restorer is None else restorer.feed(chunk)
                    if out:
                        sys.stdout.write(out)
                        sys.stdout.flush()
            except Exception as e:  # noqa: BLE001
                ok_stream = False
                sys.stderr.write(
                    f"[relay] {p}: stream error {type(e).__name__}: {e}\n")
            if ok_stream:
                if restorer is not None:
                    tail = restorer.flush()
                    if tail:
                        sys.stdout.write(tail)
                streamed += 1
            sys.stdout.write("\n")
            sys.stdout.flush()
            if not args.no_meter:
                usage.record(p, PROVIDERS[p][2], session_id=session,
                             latency_ms=int((time.time() - started) * 1000),
                             error=None if ok_stream else "stream error")
        sys.stderr.write(f"[relay] done. streamed {streamed}/{len(providers)} provider(s).\n")
        return

    results = []
    run_records = []  # per-call usage collected in-memory for the summary
    for p in providers:
        if p not in PROVIDERS:
            sys.stderr.write(f"[relay] skip unknown provider '{p}'\n")
            continue
        res = call_provider(
            p, sanitized, args.system, args.max_tokens, args.timeout,
            use_cache=args.cache, meter=not args.no_meter, session_id=session,
            allow_fallback=not args.no_fallback)
        if res["error"]:
            sys.stderr.write(f"[relay] {p}: ERROR {res['error']}\n")
            results.append({"provider": p, "text": None, "error": res["error"],
                            "sanitized_prompt": sanitized})
        else:
            used = res["provider"]
            note = "" if used == p else f" (fell back to {used})"
            sys.stderr.write(f"[relay] {p}: ok ({len(res['text'])} chars){note}\n")
            results.append({"provider": used, "text": res["text"], "error": None,
                            "sanitized_prompt": sanitized})
        if not args.no_meter:
            run_records.append(_rec(res["provider"], res["model"], res["usage"],
                                    cache_hit=res["cache_hit"],
                                    fallback_from=res["fallback_from"],
                                    latency_ms=res["latency_ms"]))

    ok = [r for r in results if r["text"] is not None]
    if not ok:
        sys.stderr.write("[relay] all providers failed; nothing to organize.\n")
        sys.exit(3)

    # 3) decide: optional vote -> organizer -> concat
    merged = None
    streamed_final = False
    if (args.vote or args.vote_blend) and len(ok) >= 2:
        sys.stderr.write("[relay] vote: scoring each answer ...\n")
        decided, vote_meta = vote(results, args.organizer, session,
                                  max(args.max_tokens, 2048), args.timeout,
                                  meter=not args.no_meter, use_cache=args.cache)
        if not args.no_meter:
            run_records.append(_rec(vote_meta["provider"], vote_meta["model"],
                                    vote_meta["usage"],
                                    fallback_from=vote_meta["fallback_from"],
                                    latency_ms=vote_meta["latency_ms"]))
        if decided:
            for s in decided["scores"]:
                sys.stderr.write(f"[relay]   score {s.get('provider', '?'):<13} "
                                 f"{s.get('score', '?')}/10  {s.get('reason', '')}\n")
            mean = decided["mean"]
            sys.stderr.write(
                f"[relay]   winner: {decided['best']}"
                + (f" (mean {mean:.1f})" if mean is not None else "") + "\n")
            if args.vote_blend:
                # Weighted fusion: high-scoring answers dominate the result.
                # With an organizer we feed scores into the prompt (one extra
                # call, like the plain organize path); with --no-organize or
                # an organizer failure we fall back to a deterministic,
                # zero-cost weighted concatenation.
                weighted = vote_weights(results, decided["scores"])
                sys.stderr.write(
                    "[relay]   blend weights: "
                    + ", ".join(f"{w['provider']} {w['score']:g}/10 "
                                f"({w['weight'] * 100:.0f}%)" for w in weighted)
                    + "\n")
                if args.no_organize:
                    merged = weighted_blend(weighted)
                else:
                    merged, blend_meta = organize(
                        results, args.organizer, session,
                        max(args.max_tokens, 2048), args.timeout,
                        use_cache=args.cache, meter=not args.no_meter,
                        weighted=weighted)
                    if merged is None:
                        sys.stderr.write(
                            "[relay] weighted organizer failed; using deterministic blend\n")
                        merged = weighted_blend(weighted)
                    elif not args.no_meter:
                        run_records.append(_rec(
                            blend_meta["provider"], blend_meta["model"],
                            blend_meta["usage"],
                            fallback_from=blend_meta["fallback_from"],
                            latency_ms=blend_meta["latency_ms"]))
            else:
                merged = decided["text"]

    if merged is None and args.no_organize:
        merged = "\n\n".join(f"[{r['provider']}]\n{r['text']}" for r in ok)
    elif merged is None:
        if args.stream:
            if args.cache:
                sys.stderr.write("[relay] --cache is ignored for the streamed organizer pass\n")
            sys.stderr.write(f"[relay] streaming organizer ({args.organizer}) ...\n")
            streamed_text, smeta = stream_organize(
                results, args.organizer, session, max(args.max_tokens, 2048),
                args.timeout, no_restore=args.no_restore)
            if not args.no_meter:
                # stream_text does not expose token usage, so record the call
                # (latency/error) with zero tokens rather than dropping it.
                usage.record(args.organizer, smeta["model"], session_id=session,
                             latency_ms=smeta["latency_ms"], error=smeta["error"])
                run_records.append(_rec(smeta["provider"], smeta["model"], None,
                                        latency_ms=smeta["latency_ms"]))
            if streamed_text is not None:
                merged = streamed_text
                streamed_final = True
                sys.stdout.write("\n")
                sys.stdout.flush()
        if merged is None:
            merged, org = organize(results, args.organizer, session,
                                   max(args.max_tokens, 2048), args.timeout,
                                   use_cache=args.cache, meter=not args.no_meter)
            if merged is None:
                merged = "\n\n".join(f"[{r['provider']}]\n{r['text']}" for r in ok)
            elif not args.no_meter:
                run_records.append(_rec(org["provider"], org["model"], org["usage"],
                                        fallback_from=org["fallback_from"],
                                        latency_ms=org["latency_ms"]))

    # 4) restore for the owner (the streamed organizer already restored live)
    if streamed_final:
        final = merged
    elif args.no_restore:
        final = merged
    else:
        final = privacy.restore(merged, session)

    sys.stderr.write(f"[relay] done. final length={len(final)} chars.\n")

    # 5) usage summary for this run
    if not args.no_meter and run_records:
        sys.stderr.write(_usage_summary(run_records))

    if not streamed_final:
        print(final)


if __name__ == "__main__":
    main()

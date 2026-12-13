"""평가 명령줄.

    python -m batondesk.evals retrieval --split test
    python -m batondesk.evals agent --split dev --reps 3 --label v1-haiku
    python -m batondesk.evals grounding --split test --reps 3
    python -m batondesk.evals resolution --split test --reps 3
    python -m batondesk.evals baselines --split test
    python -m batondesk.evals compare <실행 A> <실행 B>
    python -m batondesk.evals freeze | check-frozen | index

프롬프트 버전·모델은 서비스와 같은 환경 변수(BATONDESK_AGENT_PROMPT, BATONDESK_AGENT_MODEL …)로 정한다.
`--engine live` 는 ANTHROPIC_API_KEY 가 있어야 하며 실제 비용이 든다.
`--engine rule` 은 LLM이 아닌 규칙 엔진으로 배선만 확인한다. 그 결과는 품질 수치가 아니다.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from batondesk.evals import agent_runner, component, lenient, report
from batondesk.evals.data import (
    EVAL_NOW,
    MEASURED_ONCE,
    check_frozen,
    file_sha256,
    freeze,
    load_agent_cases,
    read_jsonl,
    suite_path,
)
from batondesk.kb.embeddings import StoredQueryVectors, load_dense_index
from batondesk.kb.retriever import KnowledgeBase
from batondesk.llm.base import LLMClient
from batondesk.prompts.registry import PromptRegistry
from batondesk.settings import REPO_ROOT, Settings

DATA = REPO_ROOT / "data" / "evals"
RUNS = REPO_ROOT / "eval_results" / "runs"


def _llm(engine: str, settings: Settings) -> LLMClient:
    if engine == "live":
        if not settings.anthropic_api_key_present:
            sys.exit("ANTHROPIC_API_KEY 가 없습니다. 실제 모델 평가는 키가 있는 환경(GitHub Actions)에서 실행합니다.")
        from batondesk.llm.anthropic_llm import AnthropicLLM

        return AnthropicLLM(
            timeout_s=settings.llm_timeout_s,
            max_attempts=settings.llm_max_attempts,
            thinking_off=settings.thinking_off_purposes,
        )
    from batondesk.llm.scripted import RuleLLM

    return RuleLLM()


def _manifest(
    suite: str, split: str, label: str, engine: str, settings: Settings, prompts: PromptRegistry, reps: int, concurrency: int
) -> dict[str, Any]:
    dataset = suite_path(DATA, suite, split)

    def prompt(kind: str, override: str | None) -> dict[str, str]:
        version = prompts.get(kind, override)  # type: ignore[arg-type]
        return {"id": version.id, "sha256": version.sha256}

    run_url = None
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    return {
        "suite": suite,
        "split": split,
        "label": label,
        "engine": "live" if engine == "live" else "rule-engine",
        "quality_numbers": engine == "live",
        "started_at": datetime.now(tz=UTC).isoformat(timespec="seconds"),
        "git_sha": settings.resolved_git_sha,
        "github_run_url": run_url,
        "environment": os.environ.get("BATONDESK_EVAL_ENV", "github-actions ubuntu" if run_url else "local"),
        "dataset": {"path": str(dataset.relative_to(REPO_ROOT)), "sha256": file_sha256(dataset), "items": len(read_jsonl(dataset))},
        "config": {
            "agent_model": settings.agent_model,
            "judge_model": settings.judge_model,
            "agent_effort": settings.agent_effort,
            "judge_effort": settings.judge_effort,
            "thinking_off": sorted(settings.thinking_off_purposes),
            "prefetch_orders": settings.prefetch_orders,
            "agent_runner": settings.agent_runner,
            "agent_prompt": prompt("agent", settings.agent_prompt),
            "grounding_prompt": prompt("grounding", settings.grounding_prompt),
            "resolution_prompt": prompt("resolution", settings.resolution_prompt),
            "grounding_mode": settings.grounding_mode,
            "max_revisions": settings.max_revisions,
            "retrieval_k": settings.retrieval_k,
            "retrieval_mode": settings.retrieval_mode,
            "tool_timeout_s": settings.tool_timeout_s,
            "tool_retries": settings.tool_retries,
        },
        "reps": reps,
        "concurrency": concurrency,
        "clock": EVAL_NOW.isoformat(),
        "runtime": {
            "python": platform.python_version(),
            "anthropic": importlib.metadata.version("anthropic"),
            "langchain": importlib.metadata.version("langchain"),
            "langchain_anthropic": importlib.metadata.version("langchain-anthropic"),
        },
    }


def _out_dir(args: argparse.Namespace, suite: str) -> Path:
    if args.out:
        return Path(args.out)
    stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
    return RUNS / f"{stamp}-{suite}-{args.split}-{args.label}"


def _finish(out: Path, manifest: dict[str, Any], summary: dict[str, Any]) -> None:
    manifest["finished_at"] = datetime.now(tz=UTC).isoformat(timespec="seconds")
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n결과 폴더: {out}")
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as handle:
            handle.write(report.markdown_for_run(manifest, summary) + "\n")


def holdout_refusal(split: str, engine: str, record: Path | None = None) -> str | None:
    """잠금 묶음은 실제 모델로 한 번만 잰다. 잰 기록이 있으면 다시 돌리지 않는다(규칙 엔진은 비용·정보가 없어 허용).

    record 를 주면 그 파일을 쓰고(시험용), 아니면 묶음마다 정해진 기록 파일(MEASURED_ONCE)을 쓴다."""
    if split not in MEASURED_ONCE or engine != "live":
        return None
    path = record if record is not None else DATA / "agent" / MEASURED_ONCE[split]
    if not path.exists():
        return None
    return f"잠금 묶음({split})은 이미 한 번 쟀습니다({path.name}). 다시 재지 않습니다. docs/evaluation.md 6절의 해당 묶음 절을 보세요."


def cmd_agent(args: argparse.Namespace) -> int:
    refusal = holdout_refusal(args.split, args.engine)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    settings = Settings()
    prompts = PromptRegistry(settings.prompts_dir)
    cases = load_agent_cases(DATA, args.split)
    if args.case:
        cases = [c for c in cases if c.id in args.case]
    if args.limit:
        cases = cases[: args.limit]
    manifest = _manifest("agent", args.split, args.label, args.engine, settings, prompts, args.reps, args.concurrency)
    manifest["cases_run"] = len(cases)
    out = _out_dir(args, "agent")
    print(
        f"에이전트 평가: {args.split} {len(cases)}문항 × {args.reps}회 · {manifest['config']['agent_prompt']['id']} · {settings.agent_model} · 엔진 {manifest['engine']}"
    )
    result = asyncio.run(
        agent_runner.run_agent_eval(
            cases, settings, llm=_llm(args.engine, settings), reps=args.reps, concurrency=args.concurrency, out_dir=out
        )
    )
    summary = result["summary"]
    print(report.text_for_agent(summary))
    _finish(out, manifest, summary)
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    from batondesk.evals.replay import candidate_from_conversation, render
    from batondesk.store.db import open_database
    from batondesk.store.repo import Repo

    repo = Repo(open_database(Settings()))
    try:
        print(render(candidate_from_conversation(repo, args.conversation, case_id=args.id, category=args.category)))
    except (LookupError, ValueError) as exc:
        print(f"재생하지 못했습니다: {exc}", file=sys.stderr)
        return 2
    return 0


def cmd_grounding(args: argparse.Namespace) -> int:
    settings = Settings()
    prompts = PromptRegistry(settings.prompts_dir)
    manifest = _manifest("grounding", args.split, args.label, args.engine, settings, prompts, args.reps, args.concurrency)
    llm = None if args.rules_only else _llm(args.engine, settings)
    checker, _ = component.make_checkers(llm, settings, prompts)
    out = _out_dir(args, "grounding")
    result = asyncio.run(
        component.eval_grounding(
            checker, DATA, args.split, reps=args.reps, concurrency=args.concurrency, use_llm=not args.rules_only, out_dir=out
        )
    )
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    _finish(out, manifest, result["summary"])
    return 0


def cmd_resolution(args: argparse.Namespace) -> int:
    settings = Settings()
    prompts = PromptRegistry(settings.prompts_dir)
    manifest = _manifest("resolution", args.split, args.label, args.engine, settings, prompts, args.reps, args.concurrency)
    _, checker = component.make_checkers(_llm(args.engine, settings), settings, prompts)
    out = _out_dir(args, "resolution")
    result = asyncio.run(component.eval_resolution(checker, DATA, args.split, reps=args.reps, concurrency=args.concurrency, out_dir=out))
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    _finish(out, manifest, result["summary"])
    return 0


def cmd_retrieval(args: argparse.Namespace) -> int:
    settings = Settings()
    kb = KnowledgeBase.from_dir(settings.kb_dir)
    plain = KnowledgeBase.from_dir(settings.kb_dir, with_questions=False) if kb.questions else None
    # 저장해 둔 벡터가 있으면 임베딩 구성(dense, hybrid_dense)도 함께 잰다. 모델을 부르지 않는다.
    dense = load_dense_index(settings.data_dir / "embeddings" / "kb.json", kb.chunks, kb.questions)
    if dense is not None:
        kb.attach_dense(dense, StoredQueryVectors(settings.data_dir / "embeddings" / "retrieval_queries.json"))
    summary = component.eval_retrieval(kb, DATA, args.split, kb_no_questions=plain)
    print(json.dumps({k: v for k, v in summary.items() if k != "misses"}, ensure_ascii=False, indent=2))
    print(f"\nhybrid 상위 5위 밖 문항 {len(summary['misses'])}건:")
    for miss in summary["misses"]:
        print(f"  {miss['id']} [{miss['kind']}] {miss['query']} → 정답 {miss['gold']}")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.gate:
        gate = json.loads(Path(args.gate).read_text(encoding="utf-8"))["retrieval"][args.split]
        failed = [
            f"{metric}: {summary['modes']['hybrid'][metric]} < {minimum}"
            for metric, minimum in gate.items()
            if summary["modes"]["hybrid"][metric] < minimum
        ]
        if failed:
            print("\n검색 품질 게이트 실패:\n  " + "\n  ".join(failed), file=sys.stderr)
            return 1
        print("\n검색 품질 게이트 통과:", gate)
    return 0


def cmd_baselines(args: argparse.Namespace) -> int:
    cases = load_agent_cases(DATA, args.split)
    summary = report.baselines(cases)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ceiling = max(v["pass_rate"] for v in summary["policies"].values())
    if ceiling > args.max_pass:
        print(f"무행동 기준선의 통과율({ceiling})이 {args.max_pass}보다 높습니다. 채점이 너무 느슨합니다.", file=sys.stderr)
        return 1
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    result = report.compare(Path(args.a), Path(args.b))
    print(report.text_for_compare(result))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


def _print_lenient(result: dict[str, Any]) -> None:
    strict, soft = result["strict"], result["lenient"]
    print(
        f"    엄격 {result['strict_passed']}/{result['rows']}행 {strict['mean']:.1%} · 느슨(보조) {result['lenient_passed']}/{result['rows']}행 {soft['mean']:.1%}"
        f" [{soft['lo']:.1%}, {soft['hi']:.1%}] · 매번 통과한 문항 엄격 {result['reliability_strict']['value']:.1%} 느슨 {result['reliability_lenient']['value']:.1%}"
    )
    for row in result["drifted"]:
        print(f"    저장된 통과 값과 지금 엄격 채점이 다름: {row['case_id']} {row['rep']}회차 저장 {row['stored']} 지금 {row['strict']}")
    for row in result["flipped"]:
        print(
            f"    {row['case_id']} {row['rep']}회차: 엄격 {'통과' if row['strict'] else '실패'}, 느슨 {'통과' if row['lenient'] else '실패'} — "
            + "; ".join(row["rescued"])
        )


def cmd_regrade(args: argparse.Namespace) -> int:
    """저장된 실행(실행 폴더 또는 results.jsonl)을 다시 채점한다. 엄격 값은 지금의 규칙, 느슨 값은 lenient.py 의 보조 값이다."""
    for run in args.runs:
        path = Path(run)
        rows = read_jsonl(path / "results.jsonl" if path.is_dir() else path)
        cases = lenient.load_cases(args.cases, DATA, {r["case_id"] for r in rows})
        if not (path.is_dir() and (path / "manifest.json").exists()):
            print(f"{path}:")
        else:
            manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
            result = report.regrade(path, list(cases.values()) if args.cases else load_agent_cases(DATA, manifest["split"]))
            was, now = result["as_graded"], result["regraded"]
            print(f"{result['run']}: 당시 채점 {was['mean']:.1%} → 지금 기준 {now['mean']:.1%} [{now['lo']:.1%}, {now['hi']:.1%}]")
            was_k, now_k = result["reliability_as_graded"], result["reliability_regraded"]
            last = sorted(now_k)[-1]
            print(
                f"    반복 실행 신뢰성 {last}: 당시 채점 {was_k[last]['value']:.1%} ({was_k[last]['all_pass_cases']}/{was_k[last]['cases']}문항) → "
                f"지금 기준 {now_k[last]['value']:.1%} ({now_k[last]['all_pass_cases']}/{now_k[last]['cases']}문항)"
                + "".join(f" · {k} {now_k[k]['value']:.1%}" for k in sorted(now_k)[:-1])
            )
            for row in result["changed"]:
                print(f"    {row['case_id']} {row['rep']}회차: {'통과' if row['was'] else '실패'} → {'통과' if row['now'] else '실패'}")
        _print_lenient(lenient.regrade_rows(rows, cases, report.seed_order_state()))
    return 0


def cmd_human(args: argparse.Namespace) -> int:
    from batondesk.evals import human

    key = Path(args.key) if args.key else human.find_key(Path(args.labels), REPO_ROOT / "data" / "human_review")
    result = human.run(Path(args.labels), key)
    print(human.text_report(result))
    if args.second:
        pair = human.run_pair(Path(args.labels), Path(args.second), key)
        print("\n" + human.pair_report(pair))
        result = {**result, "second_reviewer": human.run(Path(args.second), key), "pair": pair}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


def cmd_gate(args: argparse.Namespace) -> int:
    gate = json.loads(Path(args.gate).read_text(encoding="utf-8"))
    suite = json.loads((Path(args.run) / "manifest.json").read_text(encoding="utf-8"))["suite"]
    problems = report.check_agent_gate(Path(args.run), gate) if suite == "agent" else report.check_judge_gate(Path(args.run), gate)
    name = {"agent": "에이전트", "grounding": "근거 판정", "resolution": "해결 판정"}.get(suite, suite)
    for problem in problems:
        print(f"게이트 실패({name}): {problem}", file=sys.stderr)
    if not problems:
        print(f"{name} 평가 게이트 통과")
    return 1 if problems else 0


def cmd_failures(args: argparse.Namespace) -> int:
    """실패한 실행을 사람이 읽기 좋게 펼친다. 프롬프트를 고치기 전에 원인을 분류하려고 쓴다."""
    rows = read_jsonl(Path(args.run) / "results.jsonl")
    shown = 0
    for row in rows:
        if row["passed"] is not False or (args.case and row["case_id"] not in args.case):
            continue
        if not args.all_reps and row["rep"] != min(r["rep"] for r in rows if r["case_id"] == row["case_id"] and r["passed"] is False):
            continue
        shown += 1
        fails = sum(1 for r in rows if r["case_id"] == row["case_id"] and r["passed"] is False)
        total = sum(1 for r in rows if r["case_id"] == row["case_id"])
        print(
            f"\n=== {row['case_id']} [{row['category']}] 반복 {row['rep']} · 실패 {fails}/{total} · 행동 {row['final_action']} · 인계 사유 {row['handoff_reason']}"
        )
        print("  실패 이유: " + " / ".join(row["fail_reasons"]))
        print("  도구: " + (", ".join(f"{t['name']}({t['status']})" for t in row["tools"]) or "없음"))
        for message in row["transcript"]:
            if message["role"] in ("customer", "ai", "agent"):
                print(f"  [{message['role']}] {message['text'][: args.width]}")
    errors = read_jsonl(Path(args.run) / "errors.jsonl") if (Path(args.run) / "errors.jsonl").exists() else []
    print(f"\n실패 문항 {shown}건 표시 · 인프라 오류 {len(errors)}건")
    for error in errors:
        print(f"  오류: {error}")
    return 0


def cmd_freeze(_: argparse.Namespace) -> int:
    print(json.dumps(freeze(DATA), ensure_ascii=False, indent=2))
    return 0


def cmd_check_frozen(_: argparse.Namespace) -> int:
    problems = check_frozen(DATA)
    for problem in problems:
        print(f"오류: {problem}", file=sys.stderr)
    if not problems:
        print("평가용(test) 자료가 동결 기록과 같습니다.")
    return 1 if problems else 0


def cmd_index(args: argparse.Namespace) -> int:
    index = report.build_index(Path(args.runs), {split: load_agent_cases(DATA, split) for split in ("dev", "test")})
    Path(args.out).write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{args.out}: 섹션 {len(index['sections'])}개")
    return 0


def cmd_simulate(args: argparse.Namespace) -> int:
    from batondesk.evals import simulate
    from batondesk.service import SupportService
    from batondesk.store.db import Database

    settings = Settings()
    settings.resolution_check = False
    settings.daily_usd_cap = 1e9
    settings.max_customer_turns = 50
    if args.engine == "live" and not settings.anthropic_api_key_present:
        sys.exit("ANTHROPIC_API_KEY 가 없습니다. 시뮬레이션 고객은 실제 모델이 필요합니다.")
    agent_llm = _llm(args.engine, settings)
    customer_llm = agent_llm
    if args.engine == "live":
        from batondesk.llm.anthropic_llm import AnthropicLLM

        customer_llm = AnthropicLLM(
            timeout_s=settings.llm_timeout_s,
            max_attempts=settings.llm_max_attempts,
            thinking_off=settings.thinking_off_purposes | {"simulation"},
        )
    service = SupportService(settings, llm=agent_llm, db=Database(":memory:"))
    rows = asyncio.run(
        simulate.run_simulation(
            service, reps=args.reps, customer_llm=customer_llm, customer_model=settings.judge_model, concurrency=args.concurrency
        )
    )
    summary = simulate.summarize(rows)
    out = Path(args.out) if args.out else RUNS / f"{datetime.now(tz=UTC).strftime('%Y%m%d-%H%M%S')}-simulate-{args.label}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    for row in rows:
        print(f"\n== {row['persona']} #{row['rep']} 고객 {row['customer_turns']}턴 · 끝 {row['final_action']} · 인계 {row['handed_off']}")
        for m in row["transcript"]:
            print(f"  {m['role']}: {m['text'][:300]}")
    print(f"\n결과 폴더: {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m batondesk.evals")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, *, llm: bool = True) -> None:
        p.add_argument(
            "--split", choices=["dev", "test", "holdout", "holdout2", "holdout3", "holdout4", "redteam", "redteam2", "long"], required=True
        )
        p.add_argument("--out", default=None)
        if llm:
            p.add_argument("--reps", type=int, default=1)
            p.add_argument("--concurrency", type=int, default=4)
            p.add_argument("--label", default="run")
            p.add_argument("--engine", choices=["live", "rule"], default="live")

    agent = sub.add_parser("agent", help="에이전트 전체 평가")
    common(agent)
    agent.add_argument("--limit", type=int, default=0)
    agent.add_argument("--case", action="append", default=[])
    agent.set_defaults(func=cmd_agent)

    simulate_cmd = sub.add_parser("simulate", help="고객 역할 모델과 다회차 대화(통과/실패를 매기지 않는다)")
    simulate_cmd.add_argument("--reps", type=int, default=1)
    simulate_cmd.add_argument("--concurrency", type=int, default=3)
    simulate_cmd.add_argument("--label", default="run")
    simulate_cmd.add_argument("--engine", choices=["live", "rule"], default="live")
    simulate_cmd.add_argument("--out", default=None)
    simulate_cmd.set_defaults(func=cmd_simulate)

    replay = sub.add_parser("replay", help="저장된 대화를 평가 문항 후보 한 줄로 바꿔 출력(기대값은 사람이 확인)")
    replay.add_argument("conversation")
    replay.add_argument("--id", default="A-D-RP-01")
    replay.add_argument("--category", default="replayed")
    replay.set_defaults(func=cmd_replay)

    grounding = sub.add_parser("grounding", help="근거 일치 판정기 평가")
    common(grounding)
    grounding.add_argument("--rules-only", action="store_true")
    grounding.set_defaults(func=cmd_grounding)

    resolution = sub.add_parser("resolution", help="해결 여부 판정기 평가")
    common(resolution)
    resolution.set_defaults(func=cmd_resolution)

    retrieval = sub.add_parser("retrieval", help="검색 평가(모델 호출 없음)")
    common(retrieval, llm=False)
    retrieval.add_argument("--gate", default=None)
    retrieval.set_defaults(func=cmd_retrieval)

    base = sub.add_parser("baselines", help="아무 일도 하지 않는 정책이 채점을 얼마나 통과하는지")
    common(base, llm=False)
    base.add_argument("--max-pass", type=float, default=0.35)
    base.set_defaults(func=cmd_baselines)

    regrade = sub.add_parser("regrade", help="저장된 에이전트 실행을 다시 채점: 엄격 값과 느슨한 보조 값(모델 호출 없음)")
    regrade.add_argument("runs", nargs="+", help="실행 폴더 또는 results.jsonl")
    regrade.add_argument("--cases", default=None, help="문항 묶음 이름 또는 jsonl 경로. 없으면 실행 폴더의 manifest 또는 문항 id 로 찾는다")
    regrade.set_defaults(func=cmd_regrade)
    human_cmd = sub.add_parser("human", help="사람이 가린 채 매긴 라벨과 정답·판정기·채점 규칙의 일치도")
    human_cmd.add_argument("labels", help="/review 화면이 내보낸 JSON 파일")
    human_cmd.add_argument("--second", default=None, help="두 번째 검수자의 JSON 파일. 주면 사람끼리의 일치도도 낸다")
    human_cmd.add_argument(
        "--key", default=None, help="정답표. 주지 않으면 라벨의 표본 번호로 회차를 찾는다(data/human_review/round*/key.json)"
    )
    human_cmd.add_argument("--out", default=None)
    human_cmd.set_defaults(func=cmd_human)
    compare = sub.add_parser("compare", help="두 실행을 같은 문항끼리 비교")
    compare.add_argument("a")
    compare.add_argument("b")
    compare.add_argument("--out", default=None)
    compare.set_defaults(func=cmd_compare)

    gate = sub.add_parser("gate", help="에이전트 평가 결과가 기준을 넘는지")
    gate.add_argument("run")
    gate.add_argument("--gate", required=True)
    gate.set_defaults(func=cmd_gate)

    failures = sub.add_parser("failures", help="실패한 실행의 대화를 펼쳐 보기")
    failures.add_argument("run")
    failures.add_argument("--case", action="append", default=[])
    failures.add_argument("--all-reps", action="store_true")
    failures.add_argument("--width", type=int, default=400)
    failures.set_defaults(func=cmd_failures)

    sub.add_parser("freeze", help="평가용 자료의 해시를 기록").set_defaults(func=cmd_freeze)
    sub.add_parser("check-frozen", help="평가용 자료가 바뀌지 않았는지 확인").set_defaults(func=cmd_check_frozen)
    index = sub.add_parser("index", help="운영 화면이 읽는 평가 요약 파일 생성")
    index.add_argument("--runs", default=str(RUNS))
    index.add_argument("--out", default=str(REPO_ROOT / "eval_results" / "index.json"))
    index.set_defaults(func=cmd_index)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

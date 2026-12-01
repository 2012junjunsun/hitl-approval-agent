# langfuse_experiment.py —— 把 golden.jsonl 接入 Langfuse experiment
# 设计原则: 复用 eval_runner.py 的 run_case / grade，业务源码一行不动。
#
# 用法:
#   python evals/langfuse_experiment.py --dry-run    # 只跑本地逻辑，不连 Langfuse，不需要 SDK
#   python evals/langfuse_experiment.py --seed       # 把 10 条样本写入 Langfuse dataset
#   python evals/langfuse_experiment.py              # 真跑 experiment 并写回分数
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

# 让本文件既能直接运行、也能被 import（evals/ 目录不是 Python 包）
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from eval_runner import grade, run_case  # noqa: E402

# SDK未安装时用轻量替身，使 --dry-run 在无 SDK 环境下也能验证逻辑
try:
    from langfuse import Evaluation, get_client
except ImportError:
    get_client = None

    class Evaluation:
        def __init__(self, name, value):
            self.name = name
            self.value = value


GOLDEN = HERE / "golden.jsonl"
DATASET_NAME = "hitl-golden-v1"
EVALUATOR_VERSION = "hitl-golden-checks-v1"


def load_cases():
    """读取 golden.jsonl，每行一个 JSON 对象。"""
    return [json.loads(line) for line in
            GOLDEN.read_text(encoding="utf-8").splitlines() if line.strip()]


def build_items(cases):
    """把内部 case 结构转换为 Langfuse dataset item 的三段结构。

    input          -> 喂给 task（整个 case，因为 run_case 需要 script/turns）
    expected_output-> 喂给 evaluator（ grade 的期望值）
    metadata       -> 只给评测层，绝不喂给被测 Agent
    """
    return [{
        "input": case,
        "expected_output": case["expected"],
        "metadata": {"case_id": case["id"], "category": case["category"],
                     "tags": case.get("tags", [])},
    } for case in cases]


def task(*, item, **kwargs):
    """Langfuse 对每条样本调用一次：跑真实 graph，返回 observed 字典。

    item 形态因运行模式而异：
      - dataset 模式：DatasetItem 对象，输入在 item.input
      - 本地 data 模式：字典，输入在 item["input"]
    两种都兼容，dry-run 与真实 experiment 共用同一份 task。
    **kwargs 接住 SDK 额外传入的关键字参数（必须接，否则 SDK 传字段时报错）。
    """
    case = (item.get("input") if isinstance(item, dict)
            else getattr(item, "input", None))
    if case is None:
        raise ValueError("Experiment item 缺少 input")
    with tempfile.TemporaryDirectory() as d:
        return run_case(case, Path(d))


def evaluator_passed(*, output, expected_output, **kwargs):
    """逐字段判定是否全部通过 -> 布尔分数 0/1。"""
    checks = grade(expected_output, output)
    return Evaluation(name="hitl_checks_passed",
                      value=float(all(c["ok"] for c in checks)))


def evaluator_rate(*, output, expected_output, **kwargs):
    """逐字段通过比例 -> 数值分数 0~1，用于看趋势而不只是红/绿。"""
    checks = grade(expected_output, output)
    return Evaluation(name="hitl_checks_rate",
                      value=sum(c["ok"] for c in checks) / len(checks))


def app_version():
    """从 git 读取当前 commit hash，把结果与代码版本绑定。"""
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=HERE.parent,
            text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return "unknown"


def experiment_metadata():
    """三项绑定：代码版本、题目指纹、评测器版本。"""
    return {
        "application_version": app_version(),
        "cases_sha256": hashlib.sha256(GOLDEN.read_bytes()).hexdigest(),
        "evaluator_version": EVALUATOR_VERSION,
    }


def seed_dataset(langfuse, cases):
    """把 10 条样本写入 Langfuse dataset；重复运行是更新而非新增。"""
    langfuse.create_dataset(name=DATASET_NAME)
    for case in cases:
        langfuse.create_dataset_item(
            dataset_name=DATASET_NAME,
            id=case["id"],
            input=case,
            expected_output=case["expected"],
            metadata={"category": case["category"], "tags": case.get("tags", [])},
        )
    langfuse.flush()
    print(f"dataset '{DATASET_NAME}' 已写入 {len(cases)} 条样本")


def dry_run(cases):
    """本地验证 task + evaluator 链路，不连 Langfuse、不需要 SDK。"""
    rows = []
    for case in cases:
        item = {"input": case, "expected_output": case["expected"],
                "metadata": {"case_id": case["id"]}}
        try:
            out = task(item=item)
            passed = evaluator_passed(output=out, expected_output=case["expected"])
            rate = evaluator_rate(output=out, expected_output=case["expected"])
            rows.append((case["id"], passed.value, rate.value))
            print(f"{case['id']}  passed={passed.value:.0f}  rate={rate.value:.2f}")
        except Exception as exc:
            print(f"{case['id']}  ERROR  {type(exc).__name__}: {exc}")
            rows.append((case["id"], 0.0, 0.0))
    n = len(rows)
    print(f"\n本地校验: {sum(r[1] for r in rows):.0f}/{n} passed, "
          f"平均字段通过率 {sum(r[2] for r in rows) / n:.2%}")
    print(f"metadata 将写入: {json.dumps(experiment_metadata(), ensure_ascii=False)}")
    return 0 if all(r[1] == 1.0 for r in rows) else 1


def main():
    cases = load_cases()
    if "--dry-run" in sys.argv:
        return dry_run(cases)
    if get_client is None:
        print("Langfuse SDK 未安装。先执行: uv sync --extra eval")
        return 2
    langfuse = get_client()
    assert langfuse.auth_check(), "Langfuse 认证失败，请检查环境变量"
    if "--seed" in sys.argv:
        seed_dataset(langfuse, cases)
    # 走 dataset 模式而非本地 data 模式：SDK 会为每个 item 绑定 dataset_id，
    # 从而在 result 中生成可直接打开的 dataset_run_url（GitHub 证据链要的就是它）。
    dataset = langfuse.get_dataset(DATASET_NAME)
    assert len(dataset.items) == len(cases), (
        f"Dataset 样本数不符: 期望 {len(cases)}，实际 {len(dataset.items)}；请先 --seed"
    )
    result = dataset.run_experiment(
        name="HITL golden regression",
        task=task,
        evaluators=[evaluator_passed, evaluator_rate],
        metadata=experiment_metadata(),
    )
    print(result.format())
    # SDK 4.18 暴露 dataset_run_url / experiment_id；更新版文档用 experiment_url。
    # 三选一，兼容不同 SDK 版本，任一存在即证明 Langfuse 已接收数据。
    exp_url = (getattr(result, "dataset_run_url", None)
               or getattr(result, "experiment_url", None)
               or getattr(result, "experiment_id", None))
    assert exp_url, "Langfuse 未接受数据（检查 key / base_url / 项目）"
    print(f"experiment 链接/ID: {exp_url}")
    langfuse.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())

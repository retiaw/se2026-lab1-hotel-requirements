# 运行与复核

以下命令从解压后的实验四目录运行。程序依赖标准库、SQLite 3.35 或更新版本及 Asia/Shanghai 时区数据。实验使用 macOS、Python 3.9.6 和 3.13.5。测试依赖与分析工具分别安装，建议使用独立的虚拟环境。

```sh
python -m pip install -r test/requirements.txt -r analyze/requirements.txt
PYTHONPATH=project python -m pytest -q project/tests test
PYTHONPATH=project python -m pytest -q --hypothesis-show-statistics test/fuzz
PYTHONPATH=project python -m coverage run --branch --source=boan.catalog -m pytest -q test/unit/test_night.py
python -m coverage json -o coverage.json
```

覆盖率取 coverage.json 中 catalog.py 的 functions → _night。results 目录保存了分版本输出和函数覆盖率。test/fuzz/minimal_input.json 由测试加载，独立运行下面的 test_replay 可检查真实报价进程的退出码与输出。更换 PYTHONPATH 后应新起一个 Python 进程。

## 还原比较版本

project/boan 是修复版。baseline.patch 将其还原为实验三交付代码，seeded.patch 只在基线上植入三处报价缺陷。reconstruct.py 使用系统 patch 命令向新目录写入副本。以下两个目标目录在第一次执行前应不存在。

```sh
python test/reconstruct.py baseline .agent/baseline
python test/reconstruct.py seeded .agent/seeded
PYTHONPATH=.agent/seeded python -m pytest -q test/unit
PYTHONPATH=.agent/seeded python -m pytest -q --hypothesis-show-statistics test/fuzz
PYTHONPATH=.agent/seeded python -m pytest -q -s test/fuzz/test_quote_prices.py::test_replay
PYTHONPATH=project python -m pytest -q -s test/fuzz/test_quote_prices.py::test_replay
python analyze/Z3/check.py .agent/seeded/boan/catalog.py
python analyze/Z3/replay.py project/boan/catalog.py analyze/Z3/seeded.json
PYTHONPATH=.agent/baseline python analyze/Agent/check_stock_state.py
```

植入版的上述 pytest 用例包含预期失败。运行原项目的 12 项测试时，直接以 project/tests 为测试目录即可；可以通过 PYTHONPATH 选择三种源码版本中的任意一种。在原项目的 README 中还可查看各子命令的用法。

## 持续集成配置

课程仓库在根目录使用 `.github/workflows/ci.yml`，压缩包将同一配置保存在 `project/.github/workflows/ci.yml`。工作目录是 `lab4/实验4_241220011_刘浩宸`，其中 `project` 和 `test` 并列。工作流在 Ubuntu 24.04 上分别用 Python 3.9 和 3.13 执行全部回归测试。

提交 `b936e17` 推送到 `lab4` 后，两组作业的所有步骤均成功。原始页面截图位于 `figures/github-actions.png`，运行与步骤的核对记录位于 `test/results/github-actions.json`。[GitHub Actions 第 2 次运行](https://github.com/retiaw/se2026-lab1-hotel-requirements/actions/runs/47734188394)

# SLAI-Coffee

## 梧桐咖啡群聊版

本分支的群聊工作台位于 [coffee_scheduler](coffee_scheduler/README.md)。使用 Python 3.10 或更新版本，从该目录运行 python app.py。演示时钟支持设定开班前时刻和按分钟推进，可分别模拟员工请假、邀约与回复的时间。

连锁咖啡店突发请假与动态排班智能体。停网时仍可从固定班段样例完成登记、筛选、替补确认与店长审批。

## 本地启动

在项目目录执行，使用 Python 3.9 或更新版本。原生网页可直接用 Python 标准库运行。

```bash
python3 web_demo.py
```

打开 [原生排班工作台](http://127.0.0.1:8765)。可以选择员工并输入「发烧了，明早来不了」或「周六早班请假」，预览后确认登记。输入不明确时，可按所选班段直接预览。

如需使用 Streamlit 入口，运行以下命令。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m streamlit run app.py
```

打开 [排班工作台](http://127.0.0.1:8501)。工作台使用 8 位模拟员工和模拟门店规则。回复和审批都在页面内模拟。

## 三分钟演示

1. 选择林岚，用「明早来不了」预览周六 08:00–12:00 后确认。班表缺 1 名持证资深咖啡师。许晨预计周工时 42 小时，超过模拟上限 40 小时。
2. 模拟周楠拒绝，再模拟陈曦同意。班表恢复 3 人，人工成本从 328 元变为 336 元。变更单列出员工周工时，支持下载 JSON。也可以从新演示直接让周楠同意，此时成本为 312 元。
3. 追加陈曦同一班段请假。可审批「跨店借调」或「临时暂停复杂饮品」。审批后仍显示岗位缺口。
4. 刷新页面查看保存的班表、变更单和日志。用 `python3 web_demo.py --db .runtime/second-demo.sqlite3` 开启另一轮演示，必要时用 `--port 8766` 更换端口。Streamlit 可通过侧栏开启新演示。

原生网页、CLI 和原有 Streamlit 共享排班逻辑，默认共用 `.runtime/default.sqlite3`。样例在 `data/`，可用 `SLAI_RUNTIME_DIR` 指定其他运行目录。

## 命令行演示

```bash
python3 cli.py
python3 cli.py --demo normal
python3 cli.py --demo decline
python3 cli.py --demo shortage
python3 cli.py --demo additional
```

交互模式支持录入、预览、确认或取消、回复邀请、查看记录和审批，也可用 `--db` 指定 SQLite 文件。四种自动演示各自使用一份临时样例。

## 可选模型接入

设置 `SLAI_MODEL_URL`（完整的 Chat Completions 地址）和 `SLAI_MODEL_NAME`，并按服务要求设置 `SLAI_MODEL_API_KEY`。执行 `python3 cli.py --check-model` 可向配置的服务发送两条模拟消息，验证班次匹配和工时拦截。自检使用独立临时数据库。

原生网页和交互 CLI 用 `--model` 开启模型解析。Streamlit 配置环境变量后使用同一解析器。模型负责提取请假信息，店长核对后登记，候补、成本和班表由本地规则处理。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
```

详见 [实施方案](docs/implementation-plan.md)。

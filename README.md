# SLAI-Coffee

连锁咖啡店突发请假与动态排班智能体。停网时仍可从固定班段样例完成登记、筛选、替补确认与店长审批。

## 本地启动

在项目目录执行，使用 Python 3.9 或更新版本。原生网页可直接用 Python 标准库运行。

```bash
python3 web_demo.py
```

打开 [原生排班工作台](http://127.0.0.1:8765)。在「门店工作群」切换模拟发言身份，发送请假、确认或调班回复。聊天框下方的快捷按钮也会发送一条群消息。

如需使用 Streamlit 入口，运行以下命令。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m streamlit run app.py
```

打开 [Streamlit 排班工作台](http://127.0.0.1:8501)。两个网页入口使用同一个模拟工作群、8 位虚构员工和演示门店规则。

## 三分钟演示

1. 以林岚身份发「发烧了，明早来不了」。排班助手会在群里给出周六 08:00–12:00 班次。林岚发「确认请假」或点「确认整班请假」后，才会在班表中登记并邀请周楠。可在「补位进度」核对许晨因预计 42 小时超过上限而被拦截。
2. 切换为周楠并发「家里有事，拒绝邀约」，助手会邀请陈曦。以陈曦身份发「八点到十二点我都能顶」或点「接受整班」。班表恢复 3 人，班段人工成本由 328 元变为 336 元。「变更单」支持下载 JSON。新演示里也可让周楠直接接受，成本为 312 元。
3. 以陈曦身份发「周六早班请假」并在群中确认。切换至店长，在群里审批跨店借调或临时暂停复杂饮品。审批后仍显示岗位缺口。
4. 刷新页面可继续查看保存的群消息、待办、班表和变更单。用 `python3 web_demo.py --db .runtime/second-demo.sqlite3` 开启另一轮演示，必要时用 `--port 8766` 更换端口。Streamlit 可通过侧栏开启新演示。

原生网页、Streamlit 和 CLI 共享排班逻辑，默认共用 `.runtime/default.sqlite3`。网页的群聊记录也存于该库。样例在 `data/`，可用 `SLAI_RUNTIME_DIR` 指定其他运行目录。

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

原生网页和交互 CLI 用 `--model` 开启请假解析。Streamlit 配置环境变量后使用同一解析器。模型仅提取请假信息，确认、邀约回复、工时检查和班表写入由本地逻辑处理。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
```

详见 [实施方案](docs/implementation-plan.md)。

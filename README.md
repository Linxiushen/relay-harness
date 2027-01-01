# Relay Harness

一个面向个人的本地对话工作台。在同一个会话中选择 DeepSeek、Kimi 或 MiniMax。切换模型时可以继续最近的对话，也可以只发送当前消息。请求中断后，打开会话即可看到原问题并决定是否重试。

## 运行

需要 Python 3.11 或更高版本。无需安装依赖。进入本目录后执行：

```sh
python relay.py
```

在浏览器中访问 <http://127.0.0.1:8765/>。选择「演示中断与重试」可体验完整恢复流程。演示模式在本地生成固定样式的回答，无需 API 密钥。使用 `--db 路径` 指定数据文件，使用 `--port 端口` 修改本地端口。默认数据文件为 `~/.relay-harness/sessions.sqlite3`。

## 接入模型

在启动 Relay 的环境中设置对应密钥，再打开模型选单。设置环境变量时使用自己的密钥。

| 模型 | 环境变量 | 官方接口 |
| --- | --- | --- |
| DeepSeek V4 Flash | `DEEPSEEK_API_KEY` | [DeepSeek Chat Completion](https://api-docs.deepseek.com/api/create-chat-completion/) |
| Kimi K3.1 Pro | `MOONSHOT_API_KEY` | [Kimi 中国站](https://platform.moonshot.cn/docs/guide/kimi-k3-1-pro-quickstart) |
| MiniMax M4 | `MINIMAX_API_KEY` | [MiniMax 国际站](https://platform.minimax.io/docs/api-reference/text-openai-api) |

Relay 将 API 密钥保留在服务进程的环境变量中。对话保存在本地 SQLite 文件中。默认路径下的数据由本机账户管理。每条文字请求最多发送最近八轮已完成的问答。历史中有其他模型或演示产生的内容时，Relay 会在发送前确认目标供应商和问答轮数。

请求发出前先存盘。进程重启后，上次未确认完成的请求显示为可重试。Relay 仅在你明确重试时再次调用模型。首次请求的结果不明时，重试可能额外计费。跳过的消息仍在本地记录中，后续请求的历史会排除它。

模型返回时，如果 SQLite 被占用，Relay 会先把回复或错误写入数据库旁的 `<数据库文件名>.results` 目录，再等待写入 SQLite。等待期间会占用一个请求名额。结果文件写完并改名后，即使进程被终止，下次启动也会恢复同一请求的本次结果，无需再次调用模型。写入 SQLite 后会清理结果文件。结果文件含本地对话内容，请与数据库一同妥善保管。

如果进程在结果文件写完前终止，或目录无法写入且进程未等到数据库解锁，重启后该请求仍需手动重试。启动时遇到无法读取的结果文件，Relay 会记录警告、保留原文件并继续恢复其他请求。

## 验证范围

```sh
python -B -m unittest -v test_relay
```

测试通过本地 HTTP 验证跨模型确认、仅发当前消息、重复请求合并、失败后跳过，以及终止和重启进程后的手动恢复。模型适配器通过官方接口文档和本地替身测试确认请求形状。本阶段没有对真实供应商发起推理请求。

此版本提供单人、单机的文字对话。持久化状态和扩展模型的代码分别位于 `relay.py` 和 `providers.py`。会话存储和发送状态机与界面分离，可作为后续增加受确认工具调用和工作流恢复的基础。

采用 [MIT 许可证](LICENSE)。

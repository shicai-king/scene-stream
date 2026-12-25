[Scene Stream](../README.md) / 交互演示

# 观察视频如何响应新提示词

双路演示允许两条视频独立换景。若想让两条视频用相同起点、同时收到同一句话，请使用[策略对照页](compare/README.md)。

## 在 GPU 主机上运行

从仓库根目录执行。先完成[环境和权重安装](../README.md#部署与实验)。可以再次检查基础模型和图文匹配模型 CLIP 的文件摘要。

```bash
python3 scripts/verify_models.py
python3 scripts/verify_models.py --manifest configs/clip.sha256.json --report results/raw/clip.json
npm --prefix demo ci
npm --prefix demo run build
GPU=0
runtime/hub-env/bin/python -m longlive.serving.shared --gpu "$GPU"
```

`GPU` 必须是自己获准使用的空闲物理卡。这个入口使用 40 GiB 的预算和 39 GiB 的 PyTorch 分配上限，实测设备为 A800 80 GB。服务启动就会加载模型、预热单路和双路计算，然后开始生成。它只在本机创建 Unix 套接字，也就是一个仅在服务器内部接收连接的文件路径。终端会打印一行 `SOCKET=/…/stream.sock`。

## 在自己的浏览器里连接

另开本地终端，把服务器输出的整行 `SOCKET=…` 复制进去，再执行下面的命令。将 `user@host` 替换为有权限访问的服务器。SSH 会把本机端口连接到远端的套接字。

```bash
ssh -NT -o ExitOnForwardFailure=yes -L "127.0.0.1:18788:$SOCKET" user@host
```

打开 [127.0.0.1:18788](http://127.0.0.1:18788/)。网页只供可信用户访问，没有账户隔离。选择小丑鱼，点击电车再发送，等画面变化后再试向日葵。新文字在下一次生成时生效。“已投递”只表示指令已交给生成服务。

默认两路各 512 × 288、目标 20 帧/秒，共用一个模型进程。多个观众进入同一房间会看到同一条流。关闭浏览器或 SSH 仅断开观看。**要释放此演示占用的显卡，在启动服务的终端按 Ctrl+C**，等模型子进程退出。每次启动使用新的私有目录，演示房间目录不会跨次恢复。

## 没有 GPU 时检查界面

需要 Python 3.12、uv 和 Node.js 22。以下命令从仓库根目录运行。默认启用两个模拟画面，供检查提示词、房间切换、截图和播放统计。

```bash
bash scripts/dev_mock.sh
```

打开 [127.0.0.1:8080](http://127.0.0.1:8080/)。模拟画面上的数字只反映测试传输。实际模型的[运行记录](../results/README.md)另列。

## 验证代码改动

```bash
uv sync --frozen
uv run --frozen pytest -q
npm --prefix demo ci
npm --prefix demo run build
PYTHONPATH=. .venv/bin/python scripts/export_openapi.py
git diff --exit-code -- api/openapi.yaml
```

浏览器测试需要 Playwright 的 Chromium。启动默认的双路模拟服务后，在另一终端运行以下命令。测试会发送合成提示词，只对独立的模拟服务运行。

```bash
.venv/bin/python -m playwright install chromium
.venv/bin/python scripts/browser_operations_smoke.py
.venv/bin/python scripts/browser_smoke.py
PYTHONPATH=. .venv/bin/python scripts/browser_resilience_smoke.py
```

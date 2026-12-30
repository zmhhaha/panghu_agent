# Python2D 正式预制

Python2D 和 Manim 共用八阶段工作台的素材计划、任务账本、重试预算和项目预制库。一个 Python2D 节点指定一个后端。Pillow 适合色块和剪影，Skia 适合平滑的边缘和细线。镜头仍然使用已有的渲染引擎。需要一段确定的形变、遮挡、收口或粒子轨迹时，技术策划可以选择 Python2D。静物配图仍可选图片，几何推演仍可选 Manim。允许零预制。

## 从策划到播放

1. 工作台启动时对两个后端各试画两帧。只有探针成功且正式镜头能够接收素材，策划器才会看到 `python2d`。有声项目在合稿后的资源策划中选择。新无声项目冻结可用能力，并按可用能力选技术策划协议，老任务按原提示摘要重试。
2. 策划器直接提交 `video.python2d-recipe.v1` 配方。仅接受有界的 JSON 图层、裁剪、多边形、线条、粒子和关键帧。禁止脚本、文件路径、外部网址和任意依赖。配方不超过 64 KiB，最多 32 层，分辨率上限 640×360，24 fps。全片 Python2D 与 Manim 合计最多 96 帧，Manim 单资源原限额 60 帧。图片仍有独立的次数和审核限制。
3. 工作台在固定入口的 Python 子进程中分块计算，每块最多 48 帧。超时或不完整的块不会作为成品发布。校验 RGBA PNG、尺寸和逐帧摘要。任务状态和帧缓存保存在工作台数据目录的 `*.python2d.sqlite3`，已登记的镜头素材也写入原有的 `film_prepared_resources`。备份或迁移应保留工作台库、资源账本和帧库。
4. 同一用户、同一项目，节点定义、依赖和渲染版本一致且能验真时，只调整出场帧可复用素材。跨项目重新生成。镜头需声明辅助模块、清单及全部帧包。每 8 帧一包，96 帧共 12 个包、1 份清单和 1 个共享模块。合成时按全片帧号定位，支持回看和与 Manim 同镜叠加。资源校验通过后仍需视觉审阅。

## 启用与回退

- 先更新 Agent 控制端和实际承接资源策划、无声技术策划的工作端，再更新工作台。使用同一修订的 `agent_service/profiles` 下的 `video_python2d_contract.py`、`video_resource_plan_contract.py`、`video_joint_plan_silent_contract.py`、`video_joint_plan_staged_contract.py` 和 `video_joint_plan_staged.py`。只用 `latest` 标签，通过镜像摘要和修订标签核对版本。
- 镜像将锁定依赖安装到 `/opt/python2d`，构建时以工作台用户验证两个后端。沿用可写的 `/data` 和渲染配置中的 `/tmp` 空间，无需 Docker 套接字。工作台的常规 Pillow 和 NumPy 依赖保持独立。
- 默认关闭。要启用，在工作台 Deployment 上以战略合并补丁应用 [python2d-prefabs-overlay.yaml](../deploy/python2d-prefabs-overlay.yaml)，设置 `VIDEO_PYTHON2D_PREFABS=1`。确认新任务的策划能力目录中出现两个后端。探针失败时检查工作台日志，其他可用生产者仍可工作。已冻结的资源方案不会自动替换。
- 关闭前先让已选用 Python2D 的任务完成，再移除该环境变量或设置为 `0`。保留支持读取帧包的工作台版本和持久化数据，以便已制作镜头回看。Pi 作者的局部预览只接受少数内联资源，动态帧应通过正式镜头渲染检查。

## 本机复验

在仓库根目录运行 `python -m video_workbench.examples.python2d_tangyuan --out ./tangyuan`。示例的瓷盘仅用于预览，透明素材不含背景。需要安装锁定的绘图库和 FFmpeg。将 `PYTHON2D_TEST_DEPS` 指向独立安装的绘图库目录，可运行下列测试，避免跳过真实子进程验证。

```sh
python -m pytest -q tests/agent_service/test_resource_plan_python2d.py tests/agent_service/test_silent_joint_plan_worker.py tests/video_workbench/test_staged_silent_candidate.py tests/video_workbench/test_python2d_production.py tests/video_workbench/test_film_python2d_resources.py
```

[早期试验及单独播放工具](python2d-pilot.md)保留试验时的像素上限和使用方法。

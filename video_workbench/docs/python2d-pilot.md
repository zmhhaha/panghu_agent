# Python 2D 预制试验与复现

2026-12-14 · [实施基线与里程碑](python2d-manim-wikiskill-design.md)

正式工作台现有单独的[预制接入说明](python2d-production.md)。以下记录保留 2026-12-14 隔离试验的范围和当时的限制。

**当时的试验范围** 走真实资源计划、调度账本和版本校验，消费端是独立 Canvas 预览器。未接通正式 HyperFrames 工程、线上配方 Agent 或动效库操作界面；没有发布新知识。八阶段不变。

## 复现

在仓库根目录运行。宿主需要工作台的 Python 依赖和 Pillow 12.2.0。本地 Skia 路径还要求 skia-python 144.1、NumPy 2.1.2。无 `--image` 的命令仅用于本机可信试验。

```powershell
python -B -m video_workbench.python2d_pilot ./trial/pillow --backend pillow --preview
python -B -m video_workbench.python2d_pilot ./trial/skia --backend skia --preview
python -B -m video_workbench.python2d_pilot ./trial/custom --recipe ./scene.json --start-frame 240 --preview
```

在命令输出的 `preview` 路径打开离线页面。每个版本目录保留 `recipe.json`、`manifest.json` 和透明 PNG。可用示例导出的配方作为下一次 `--recipe` 输入。[配方校验器](../python2d_renderer.py)只接受声明式 JSON，不执行用户 Python。图层支持多边形、线条、粒子、裁切及位移和透明度关键帧。

Linux Docker 模式使用[独立镜像](../motion_renderer/Dockerfile.python2d-resource)和已固定的[绘制依赖](../requirements-python2d-renderer.txt)。镜像只打 `latest` 标签；运行时传入本机已存在的镜像 ID，不跟随标签变化，不在任务中拉取或安装依赖。

```bash
docker build -f video_workbench/motion_renderer/Dockerfile.python2d-resource --build-arg SOURCE_REVISION="$(git rev-parse HEAD)" -t video-python2d-pilot:latest .
python -B -m video_workbench.python2d_pilot ./trial/isolated --backend skia --image "$(docker image inspect --format '{{.Id}}' video-python2d-pilot:latest)" --preview
```

## 实测范围

| 检查项 | 结果 |
| --- | --- |
| 共用预制 | [资源阶段](../production_resource_stage.py)要求显式提供生产者和消费者，缺一则拒绝。Manim 仍使用独立的 60 帧限制。Python 2D 试验总像素上限为 1280 × 720 × 192，单资源至多 192 帧。 |
| ARM64 绘制 | 0.5 核、384 MiB、只读、断网、非 root。相同 8 秒地下水流配方，24 fps，4 块各 48 帧。Pillow 26.254 秒、4,436,712 字节；Skia 混合 29.221 秒、8,619,189 字节。单次实测不代表通用性能排名。 |
| 复算与重试 | 同环境复算第 48 帧及局部区间 `[96,144)` 摘要一致。Docker 适配器另跑 48 帧，约 7.14 秒。跨平台不保证 PNG 字节相同。损坏块局部补绘、取消和停止不明由测试覆盖。 |
| 时钟与预览 | 双后端共 384 帧校验摘要和透明通道，桌面和移动视口检查跳帧、块边界和结束后清空。全片 `[240,432)` 的第 336 帧是局部第 96 帧。仅移动放置位置可复用 192 帧。 |
| WikiSkill | 技术策划与配方作者锁定同版，策划不取生产者专属实现；配方作者按 Canvas 宿主和实际后端筛选。关闭、无发布版、无匹配和有可用包分别记账。测试库的通过不代表活动库已有这些方法。 |

[试验入口](../python2d_pilot.py)的 `author_exercise` 供受信任的实验驱动调用。传入同一个整库适配器、批次、项目、目标与加载策略，分别提供策划和配方回调。每个回调接收任务、检索和读取工具，返回结果及声明采用的包摘要列表；未读正文不能声明采用。策划返回 `backend` 和 `reason`，配方必须遵守所选后端。`authoring.json` 区分读取与声明采用，不证明真实 Agent 使用、画面可见或用户认可。直接运行上面的 CLI 使用现成配方，不虚构这两次调用。

## 后续放行

1. [四片登记工具](../preproduction_trials.py)核对两组太阳篇、河水篇共 24 镜、4,392 帧的源码、时间轴和音视频。四片只作候选，尚未授权学习或换题。另需确定一个可复现的 Manim 几何样例。
2. 分别确认基线、修订和换题范围后，每种生产者至少用两道未参与提炼的新题盲评。独立检查实际采用和连续播放效果。受控编译、发布和回滚仍需单独验证；试验结果不会自动发布。
3. 正式开放前还需接通真实配方作者、正式宿主和评审取证，验证整片预算、音画时钟、版本回看和局部恢复。隔离样片不能代替两个真实新任务的验收。

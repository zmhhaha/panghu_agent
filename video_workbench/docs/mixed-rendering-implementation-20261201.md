# 逐镜头选择与同镜头组合：实施记录

2026-12-01。设计见 `mixed-rendering-design-20261201.md`。本记录区分源码实现、技术验证与实际服务发布；提交存在不代表线上已经启用。

## 已实现的合同与流程

新的整体策划按场景给出 `video.rendering-choices.v1`：一个初始偏好，以及一至三个可用主引擎选项。每个选项独立验证空间、镜头和质量要求。`preferred_engine` 不限制后续作者只能采用该项。策划、资源策划和模块作者分别使用 `video.joint-plan.v3`、`video.resource-plan.v2`、`video.animation-film-module.v2`，有各自冻结的合同、资源包和准入接口。

项目采用、运行、作者 offer、源码包和修订均保留逐镜头 choices 与质量绑定。新的正式运行统一使用这条流程；旧方案缺少逐镜头选择时，明确要求先更新方案，不静默改写旧方案或退回旧制作入口。历史输入、包、工具证据和已经提交的任务仍按其原 schema 校验与读取。

主引擎表达模块的运行要求：Three 可以组合 Canvas2D 和 DOM/SVG，Canvas 可以组合 DOM/SVG，纯 DOM/SVG 不能创建绘图 context。辅助技法无需作为独立主引擎选项出现。它们是作者声明，不能代替真实像素证据，也不扩大依赖库的兼容范围；现有 Canvas 水墨库没有因此自动获得 Three 兼容声明。

同一冻结目标、候选范围与已有预算内，可以修订受影响模块并选择另一主引擎。真实 store 测试覆盖 SVG 首稿改为 Canvas：源码、版本和模块摘要改变，原包、目标、录音、资产与知识选择保留；篡改目标或返回范围外引擎被拒绝。该能力不自动增加候选、换内容、发布知识或开启新影片。

固定资产 `assets/film_composition.mjs` 提供世界点矩阵投影、屏幕/世界标注、有序图层和异步资源释放。遮挡由几何拥有者提供可见性判断；overlay 需显式声明。helper 不创建 context、时钟、跨 iframe 深度或实时 Three 对象共享。它由 capabilities v5 和项目资产清单固定，未新增 legacy `motion-runtime.v3` 字段。

图片、视频学习和效果库共用 `video.rendering-method-description.v1` 提炼描述，分开保存视觉目标、方法声明、绑定源码的主后端、依赖与原证据范围。描述不推断参考视频的原始软件，不把作者声明写成已验证贡献。新输入获得共同指导，历史记录仅增加独立的提炼视图，原始操作与产物不改写。WikiSkill 的使用和多技法组合均为可选，不计入质量加分。

## 技术验证

使用正式 HyperFrames core、root、opaque realm、guard 和 channel 的三秒技术 fixture，包含相邻 Canvas、Three、SVG 镜头，以及同一 Three 模块的真实 CanvasTexture 和 SVG 标注。修复前，22 次 seek 有五次完整 PNG 不一致；修复后，逆向重入、随机、重复和 fresh 重建全部一致。修复通过新 iframe 首次按清单顺序插入，避免重排已连接 iframe 引起重载或浏览器 SVG 布局缓存变化。

组件删减对照确认实际贡献：移除纹理或几何各改变 38,499 像素，移除 SVG 改变 3,072 像素，改变几何拥有者的可见性判断改变 322 像素。解析投影、遮挡、显式置前及固定屏幕标注分别验证。完整导出 72 帧、24fps、640×360 的 H.264/AAC MP4，独立 ffprobe 和全解码通过；每个 realm 的实际 context 最大数为 Canvas 1、Three 2、SVG 0，pending RAF 及最终 iframe、roots、pending cleanup 均为零。

这是本机 Chromium 149.0.7827.55 / FFmpeg 7.1 的技术实跑，不代表 ARM 镜像准入、模型创作能力或用户艺术认可。复现脚本与说明位于 `video_workbench/examples/mixed-rendering-probe/`；生成媒体放在源码树外。

新 Agent 合同/目录/技术准入测试最终 30 项通过。WB 最终验证组分别为 10 项当前流程与修订、52 项空间/Three/静音/能力、16 项资源恢复/历史任务、17 项 API/并发/历史传输，另四项修订边界复验通过。宿主与发布配置 36 项通过；Node 专项 81 通过、一项既有 Windows symlink 跳过。各组有交集，不把它们相加成全仓用例总数。旧 spatial prompt 四项过期 SHA/前缀断言已通过独立执行 HEAD 源码证明为基线问题，未修改旧 prompt 或冻结包来迁就断言。

原 e07 评价标准和统一采样未改；本次没有自动重做 DSH 影片或发布 WikiSkill。

## 发布边界

生产角色的实际源码基线不同，不能用 WB 树覆盖所有服务。Control 需保留现有 WikiSkill 生命周期预算和 errata 资源，普通 Pi 基于实际 `93f068...`，Creator 以实测指定文件的 `5363f964...` 为基础。新的正式渲染与独立预览必须配对构建、分别验证并切换，两者使用相同运行库和宿主字节。历史冻结包的完整原始宿主字节继续归档；归档读取不授予新创作能力。ARM 真实验证、既有 Manim 消费者复验及尚未完成的上线条件见 `mixed-rendering-arm-qualification-20261201.md`。

实施过程、命令和逐项证据保存在 `D:/codex-work/operations/mixed-rendering-implementation-20261201/`。后续发布状态以该目录的发布回执为准；本文不把尚未执行的构建、准入或产品调用写成完成。
